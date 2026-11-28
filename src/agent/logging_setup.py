"""Structured logging setup.

Supports plain or JSON output to stderr and an optional session log file. A
filter guarantees secrets registered with the redactor never reach log records
even if a caller forgets to redact.

File rotation is per process start: the previous ``agent.log`` becomes
``agent.log.1`` and the old ``.1`` is overwritten, so at most two sessions are
kept.
"""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path
from typing import Any

from agent.security.credentials import Redactor


class _RedactingFilter(logging.Filter):
    """Scrub registered secret values from a record before it is formatted.

    Redaction is applied to the *fully formatted* message and, only when a
    secret is actually present, the record is rewritten with ``args`` cleared.
    This never corrupts positional format specifiers such as ``%d`` used by
    third-party loggers (httpx, etc.).
    """

    def __init__(self, redactor: Redactor) -> None:
        super().__init__()
        self.redactor = redactor

    def filter(self, record: logging.LogRecord) -> bool:
        if not self.redactor.has_secrets:
            return True
        try:
            formatted = record.getMessage()
        except Exception:  # noqa: BLE001 - never break logging because of a bad record
            return True
        redacted = self.redactor.redact(formatted)
        if redacted != formatted:
            record.msg = redacted
            record.args = ()
        return True


class _JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for key in ("request_id", "jid", "session_id", "skill"):
            value = getattr(record, key, None)
            if value is not None:
                payload[key] = value
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def _make_formatter(json_logs: bool) -> logging.Formatter:
    if json_logs:
        return _JsonFormatter()
    return logging.Formatter(
        "%(asctime)s %(levelname)-8s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def _session_file_handler(
    path: Path,
    formatter: logging.Formatter,
    redactor: Redactor | None,
) -> logging.Handler:
    if path.is_dir():
        raise IsADirectoryError(f"log path is a directory: {path}")
    parent = path.parent
    created = not parent.exists()
    parent.mkdir(parents=True, exist_ok=True)
    if created:
        try:
            parent.chmod(0o700)
        except OSError:
            pass
    if path.exists():
        path.replace(path.with_name(path.name + ".1"))
    handler = logging.FileHandler(path, mode="w", encoding="utf-8")
    handler.setFormatter(formatter)
    if redactor is not None:
        handler.addFilter(_RedactingFilter(redactor))
    try:
        path.chmod(0o600)
    except OSError:
        pass
    return handler


def configure_logging(
    level: str = "INFO",
    *,
    json_logs: bool = False,
    redactor: Redactor | None = None,
    log_file: str | Path | None = None,
) -> None:
    """Configure the root logger once at startup.

    ``log_file`` enables a per-session file; the previous file is moved to
    ``<name>.1``. File logging failures fall back to stderr only.
    """
    root = logging.getLogger()
    root.setLevel(level.upper())
    for handler in list(root.handlers):
        root.removeHandler(handler)
        try:
            handler.close()
        except Exception:  # noqa: BLE001 - best effort during reconfiguration
            pass

    formatter = _make_formatter(json_logs)
    stream = logging.StreamHandler(sys.stderr)
    stream.setFormatter(formatter)
    if redactor is not None:
        stream.addFilter(_RedactingFilter(redactor))
    root.addHandler(stream)

    if log_file:
        path = Path(log_file).expanduser()
        try:
            root.addHandler(_session_file_handler(path, formatter, redactor))
        except Exception as exc:  # noqa: BLE001 - logging must never block startup
            logging.getLogger(__name__).warning("File logging disabled (%s): %s", path, exc)

    # Third-party libraries are very chatty at DEBUG. Keep request lines at
    # INFO, but suppress low-level connection pools and SASL fallback noise.
    logging.getLogger("slixmpp").setLevel(max(logging.INFO, root.level))
    logging.getLogger("slixmpp.features.feature_mechanisms.mechanisms").setLevel(logging.WARNING)
    logging.getLogger("asyncio").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.INFO)
