"""Logging redaction must not corrupt positional format specifiers."""

from __future__ import annotations

import io
import logging

from agent.logging_setup import _RedactingFilter, configure_logging
from agent.security.credentials import Redactor


def _record(msg: str, args: tuple) -> logging.LogRecord:
    return logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg=msg,
        args=args,
        exc_info=None,
    )


def test_filter_preserves_percent_d_formatting() -> None:
    # httpx logs: 'HTTP Request: %s %s "%s %d %s"' with an int status code.
    redactor = Redactor()
    redactor.register("sk-supersecret-value")
    flt = _RedactingFilter(redactor)

    record = _record(
        'HTTP Request: %s %s "%s %d %s"',
        ("POST", "https://example.com", "HTTP/1.1", 200, "OK"),
    )
    assert flt.filter(record) is True
    # Must not raise and must render correctly.
    assert record.getMessage() == ('HTTP Request: POST https://example.com "HTTP/1.1 200 OK"')


def test_filter_redacts_secret_in_formatted_message() -> None:
    redactor = Redactor()
    redactor.register("sk-supersecret-value")
    flt = _RedactingFilter(redactor)

    record = _record("using key %s now", ("sk-supersecret-value",))
    flt.filter(record)
    assert "sk-supersecret-value" not in record.getMessage()
    assert "***" in record.getMessage()


def test_filter_noop_without_secrets() -> None:
    flt = _RedactingFilter(Redactor())
    record = _record("plain %d message", (7,))
    flt.filter(record)
    assert record.getMessage() == "plain 7 message"


def test_configure_logging_survives_percent_d() -> None:
    redactor = Redactor()
    redactor.register("sk-supersecret-value")
    buffer = io.StringIO()
    configure_logging("INFO", redactor=redactor)
    root = logging.getLogger()
    root.addHandler(logging.StreamHandler(buffer))

    # This must not emit a "Logging error".
    logging.getLogger("httpx").info(
        'HTTP Request: %s %s "%s %d %s"',
        "POST",
        "https://api.example.com",
        "HTTP/1.1",
        "200",
        "OK",
    )
    # Clean up handlers we added.
    root.handlers.clear()


def _clear_root() -> None:
    root = logging.getLogger()
    for handler in list(root.handlers):
        root.removeHandler(handler)
        handler.close()


def test_file_logging_redacts_secrets(tmp_path) -> None:
    path = tmp_path / "logs" / "agent.log"
    redactor = Redactor()
    redactor.register("sk-supersecret-value")
    configure_logging("INFO", redactor=redactor, log_file=path)
    logging.getLogger("test").info("using key %s", "sk-supersecret-value")
    _clear_root()

    text = path.read_text(encoding="utf-8")
    assert "using key" in text
    assert "sk-supersecret-value" not in text
    assert "***" in text


def test_log_rotates_previous_session_to_dot_one(tmp_path) -> None:
    path = tmp_path / "agent.log"
    path.write_text("old session\n", encoding="utf-8")

    configure_logging("INFO", log_file=path)
    logging.getLogger("test").info("new session")
    _clear_root()

    assert (tmp_path / "agent.log.1").read_text(encoding="utf-8") == "old session\n"
    assert "new session" in path.read_text(encoding="utf-8")


def test_second_rotation_overwrites_dot_one(tmp_path) -> None:
    path = tmp_path / "agent.log"
    path.write_text("session one\n", encoding="utf-8")
    configure_logging("INFO", log_file=path)
    logging.getLogger("test").info("session two")
    _clear_root()

    configure_logging("INFO", log_file=path)
    logging.getLogger("test").info("session three")
    _clear_root()

    assert (tmp_path / "agent.log.1").read_text(encoding="utf-8").strip().endswith("session two")
    assert "session three" in path.read_text(encoding="utf-8")


def test_file_logging_can_be_disabled(tmp_path) -> None:
    path = tmp_path / "agent.log"
    configure_logging("INFO", log_file=None)
    logging.getLogger("test").info("stderr only")
    _clear_root()
    assert not path.exists()


def test_file_logging_failure_does_not_raise(tmp_path) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    configure_logging("INFO", log_file=blocker / "agent.log")
    assert logging.getLogger().handlers
    _clear_root()


def test_third_party_debug_noise_is_suppressed(tmp_path) -> None:
    path = tmp_path / "agent.log"
    configure_logging("DEBUG", log_file=path)
    logging.getLogger("httpcore").debug("httpcore noise")
    logging.getLogger("httpx").info("httpx request line")
    _clear_root()

    text = path.read_text(encoding="utf-8")
    assert "httpcore noise" not in text
    assert "httpx request line" in text
