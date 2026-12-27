"""Configuration loading, env expansion and validation."""

from __future__ import annotations

from pathlib import Path

import pytest

from agent.config.loader import expand_env, load_config, validate_config
from agent.errors import ConfigError

VALID = """
[xmpp]
mode = "c2s"
jid = "agent@example.com"
password = "secret"

[security]
allowed_domains = ["example.com"]

[llm]
provider = "openai"
model = "test-model"
"""


def _write(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "agent.toml"
    path.write_text(body, encoding="utf-8")
    return path


def test_load_minimal_config(tmp_path: Path) -> None:
    config = validate_config(_write(tmp_path, VALID))
    assert config.xmpp.jid == "agent@example.com"
    assert config.security.allowed_domains == ["example.com"]


def test_env_expansion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XMPP_JID", "env@example.com")
    monkeypatch.setenv("XMPP_PASSWORD", "envsecret")
    body = VALID.replace('"agent@example.com"', '"${XMPP_JID}"').replace(
        '"secret"', '"${XMPP_PASSWORD}"'
    )
    config = load_config(_write(tmp_path, body))
    assert config.xmpp.jid == "env@example.com"
    assert config.xmpp.password == "envsecret"


def test_env_default_value() -> None:
    expanded = expand_env("${MISSING_VAR:-fallback}")
    assert expanded == "fallback"


def test_missing_env_without_default_raises() -> None:
    with pytest.raises(ConfigError):
        expand_env("${DEFINITELY_MISSING_VAR_XYZ}")


def test_missing_allowlist_rejected(tmp_path: Path) -> None:
    body = VALID.replace('allowed_domains = ["example.com"]', "")
    with pytest.raises(ConfigError, match="allowed_jids|allowed_domains"):
        validate_config(_write(tmp_path, body))


def test_wildcard_requires_opt_in(tmp_path: Path) -> None:
    body = VALID.replace('["example.com"]', '["*"]')
    with pytest.raises(ConfigError, match="allow_wildcard"):
        validate_config(_write(tmp_path, body))
    body_with_flag = body.replace("[security]", "[security]\nallow_wildcard = true")
    config = validate_config(_write(tmp_path, body_with_flag))
    assert config.security.allow_wildcard is True


def test_c2s_requires_credentials(tmp_path: Path) -> None:
    body = VALID.replace('password = "secret"', 'password = ""')
    with pytest.raises(ConfigError, match="c2s"):
        validate_config(_write(tmp_path, body))


def test_nextcloud_notes_config_validation(tmp_path: Path) -> None:
    body = (
        VALID
        + """
[skills.nextcloud]
max_note_chars = 50000
search_max_notes = 250
"""
    )
    config = validate_config(_write(tmp_path, body))
    assert config.skills.nextcloud["max_note_chars"] == 50000

    for invalid in (
        "[skills.nextcloud]\nmax_note_chars = 10\n",
        "[skills.nextcloud]\nmax_note_chars = 2000000\n",
        "[skills.nextcloud]\nsearch_max_notes = 5\n",
        "[skills.nextcloud]\nsearch_max_notes = true\n",
    ):
        with pytest.raises(ConfigError):
            validate_config(_write(tmp_path, VALID + "\n" + invalid))


def test_http_upload_config_validation(tmp_path: Path) -> None:
    body = (
        VALID
        + """
[skills.http_upload]
enabled = true
max_bytes = 1048576
allow_private = false
allow_public_rooms = false
timeout = 30.0
"""
    )
    config = validate_config(_write(tmp_path, body))
    assert config.skills.http_upload["max_bytes"] == 1048576

    for invalid in (
        "[skills.http_upload]\nmax_bytes = 100\n",
        "[skills.http_upload]\nmax_bytes = 6000000\n",
        '[skills.http_upload]\nenabled = "yes"\n',
        "[skills.http_upload]\nallow_public_rooms = 1\n",
        "[skills.http_upload]\ntimeout = 0\n",
    ):
        with pytest.raises(ConfigError):
            validate_config(_write(tmp_path, VALID + "\n" + invalid))


def test_url_fetch_config_validation(tmp_path: Path) -> None:
    body = (
        VALID
        + """
[skills.url_fetch]
enabled = false
max_chars = 5000
"""
    )
    config = validate_config(_write(tmp_path, body))
    assert config.skills.url_fetch == {"enabled": False, "max_chars": 5000}

    bad_chars = (
        VALID
        + """
[skills.url_fetch]
max_chars = 100
"""
    )
    with pytest.raises(ConfigError, match="max_chars"):
        validate_config(_write(tmp_path, bad_chars))

    bad_enabled = (
        VALID
        + """
[skills.url_fetch]
enabled = "yes"
"""
    )
    with pytest.raises(ConfigError, match="enabled"):
        validate_config(_write(tmp_path, bad_enabled))


def test_require_tls_rejects_plaintext_c2s(tmp_path: Path) -> None:
    body = VALID.replace('password = "secret"', 'password = "secret"\nstarttls = false')
    body = body.replace("[security]", "[security]\nrequire_tls = true", 1)
    with pytest.raises(ConfigError, match="require_tls"):
        validate_config(_write(tmp_path, body))
    allowed = body.replace("require_tls = true", "require_tls = false")
    config = validate_config(_write(tmp_path, allowed))
    assert config.xmpp.starttls is False
    assert config.security.require_tls is False


def test_require_tls_does_not_break_component_mode(tmp_path: Path) -> None:
    body = """
[xmpp]
mode = "component"
component_jid = "agent.example.com"
secret = "component-secret"

[security]
allowed_domains = ["example.com"]
require_tls = true
"""
    assert validate_config(_write(tmp_path, body)).security.require_tls is True


def test_component_requires_secret(tmp_path: Path) -> None:
    body = """
[xmpp]
mode = "component"
component_jid = "agent.example.com"

[security]
allowed_domains = ["example.com"]
"""
    with pytest.raises(ConfigError, match="component"):
        validate_config(_write(tmp_path, body))


def test_removed_allow_sharing_is_ignored(tmp_path: Path) -> None:
    body = (
        VALID
        + """
[personas]
allow_sharing = true
"""
    )
    config = validate_config(_write(tmp_path, body))
    assert not hasattr(config.personas, "allow_sharing")


def test_redacted_hides_secrets(config) -> None:
    redacted = config.redacted()
    assert redacted["llm"]["api_key"] == "***"
    assert redacted["xmpp"]["password"] == "***"


def test_dev_command_jids_from_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ADMIN_JIDS", "alice@example.com, bob@example.com ")
    monkeypatch.setenv("ALLOWED_JIDS", "alice@example.com")
    section = '[security]\ndev_command_jids = "${ADMIN_JIDS:-}"'
    body = VALID.replace("[security]", section)
    body = body.replace(
        'allowed_domains = ["example.com"]',
        'allowed_domains = ["example.com"]\nallowed_jids = "${ALLOWED_JIDS:-}"',
    )
    config = load_config(_write(tmp_path, body))
    assert config.security.dev_command_jids == ["alice@example.com", "bob@example.com"]
    assert config.security.allowed_jids == ["alice@example.com"]


def test_string_lists_accept_toml_and_csv(tmp_path: Path) -> None:
    from agent.config.models import SecurityConfig

    as_list = SecurityConfig(dev_command_jids=["A@Example.com", "b@example.com"])
    as_csv = SecurityConfig(dev_command_jids="A@Example.com, b@example.com")
    assert (
        as_list.dev_command_jids
        == as_csv.dev_command_jids
        == [
            "a@example.com",
            "b@example.com",
        ]
    )


def test_empty_env_admin_list_is_empty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent.config.models import SecurityConfig

    monkeypatch.delenv("ADMIN_JIDS", raising=False)
    expanded = expand_env("${ADMIN_JIDS:-}")
    assert expanded == ""
    assert SecurityConfig(dev_command_jids=expanded).dev_command_jids == []


def test_scheduled_task_config(tmp_path: Path) -> None:
    body = (
        VALID
        + """
[[tasks]]
id = "morning"
schedule = "0 9 * * *"
jid = "alice@example.com"
prompt = "Morning news"
"""
    )
    config = validate_config(_write(tmp_path, body))
    assert config.tasks[0].id == "morning"
    assert config.tasks[0].schedule == "0 9 * * *"


def test_scheduled_task_rejects_invalid_schedule(tmp_path: Path) -> None:
    body = (
        VALID
        + """
[[tasks]]
id = "bad"
schedule = "not a cron"
jid = "alice@example.com"
prompt = "x"
"""
    )
    with pytest.raises(ConfigError, match="cron"):
        validate_config(_write(tmp_path, body))


def test_scheduled_task_rejects_unauthorized_target(tmp_path: Path) -> None:
    body = (
        VALID
        + """
[[tasks]]
id = "bad"
interval_seconds = 60
jid = "mallory@evil.com"
prompt = "x"
"""
    )
    with pytest.raises(ConfigError, match="unauthorized"):
        validate_config(_write(tmp_path, body))


def test_scheduled_task_requires_exactly_one_schedule(tmp_path: Path) -> None:
    body = (
        VALID
        + """
[[tasks]]
id = "bad"
interval_seconds = 60
run_at = "2026-01-01T00:00:00Z"
jid = "alice@example.com"
prompt = "x"
"""
    )
    with pytest.raises(ConfigError, match="exactly one"):
        validate_config(_write(tmp_path, body))


def test_presence_trigger_config(tmp_path: Path) -> None:
    body = (
        VALID
        + """
[[presence_triggers]]
id = "alice_online"
jid = "alice@example.com"
event = "online"
prompt = "Say hello"
"""
    )
    config = validate_config(_write(tmp_path, body))
    assert config.presence_triggers[0].id == "alice_online"


def test_presence_trigger_rejects_unauthorized_jid(tmp_path: Path) -> None:
    body = (
        VALID
        + """
[[presence_triggers]]
id = "bad"
jid = "mallory@evil.com"
event = "online"
prompt = "x"
"""
    )
    with pytest.raises(ConfigError, match="unauthorized"):
        validate_config(_write(tmp_path, body))


def test_webhook_config(tmp_path: Path) -> None:
    body = (
        VALID
        + """
[webhooks]
enabled = true
host = "127.0.0.1"
port = 8081

[[webhooks.routes]]
id = "hook"
secret = "s3cret"
jid = "alice@example.com"
prompt = "Handle it"
"""
    )
    config = validate_config(_write(tmp_path, body))
    assert config.webhooks.enabled
    assert config.webhooks.routes[0].id == "hook"


def test_webhooks_require_routes(tmp_path: Path) -> None:
    body = (
        VALID
        + """
[webhooks]
enabled = true
"""
    )
    with pytest.raises(ConfigError, match="routes"):
        validate_config(_write(tmp_path, body))


def test_webhook_rejects_unauthorized_target(tmp_path: Path) -> None:
    body = (
        VALID
        + """
[webhooks]
enabled = true

[[webhooks.routes]]
id = "hook"
secret = "s3cret"
jid = "mallory@evil.com"
prompt = "x"
"""
    )
    with pytest.raises(ConfigError, match="unauthorized"):
        validate_config(_write(tmp_path, body))


def test_webhook_rejects_unconfigured_room(tmp_path: Path) -> None:
    body = (
        VALID
        + """
[webhooks]
enabled = true

[[webhooks.routes]]
id = "hook"
secret = "s3cret"
room_jid = "room@conference.example.com"
prompt = "x"
"""
    )
    with pytest.raises(ConfigError, match="not configured"):
        validate_config(_write(tmp_path, body))


def test_pubsub_config(tmp_path: Path) -> None:
    body = (
        VALID
        + """
[[pubsub.subscriptions]]
id = "news"
service = "pubsub.example.com"
node = "news"
jid = "alice@example.com"
prompt = "Summarise"

[pubsub.pep]
enabled = true
allowed_jids = ["alice@example.com"]
event_types = ["mood"]
jid = "alice@example.com"
prompt = "React"
"""
    )
    config = validate_config(_write(tmp_path, body))
    assert config.pubsub.subscriptions[0].id == "news"
    assert config.pubsub.pep.enabled


def test_pubsub_requires_deferred(tmp_path: Path) -> None:
    body = (
        VALID
        + """
[deferred]
enabled = false

[[pubsub.subscriptions]]
id = "news"
service = "pubsub.example.com"
node = "news"
jid = "alice@example.com"
"""
    )
    with pytest.raises(ConfigError, match="deferred"):
        validate_config(_write(tmp_path, body))


def test_pubsub_subscription_requires_service(tmp_path: Path) -> None:
    body = (
        VALID
        + """
[[pubsub.subscriptions]]
id = "news"
node = "news"
jid = "alice@example.com"
"""
    )
    with pytest.raises(ConfigError, match="service"):
        validate_config(_write(tmp_path, body))


def test_subagent_config(tmp_path: Path) -> None:
    body = (
        VALID
        + """
[llm.agents.researcher]
model = "openai:gpt-4o"
skills = ["web_search"]
max_tokens = 1024
max_tool_rounds = 3
"""
    )
    config = validate_config(_write(tmp_path, body))
    assert config.llm.agents["researcher"].max_tokens == 1024


def test_subagent_rejects_invalid_limits(tmp_path: Path) -> None:
    body = (
        VALID
        + """
[llm.agents.bad]
max_tokens = 0
"""
    )
    with pytest.raises(ConfigError):
        validate_config(_write(tmp_path, body))


def test_sqlite_storage_and_memory_config(tmp_path: Path) -> None:
    body = (
        VALID
        + """
[storage]
backend = "sqlite"
data_dir = "data"
database = "state/agent.db"

[memory]
prompt_entries = 25
recall_limit = 100
"""
    )
    config = validate_config(_write(tmp_path, body))
    assert config.storage.backend == "sqlite"
    assert config.storage.database == "state/agent.db"
    assert config.memory.prompt_entries == 25


def test_removed_auto_authorize_subscriptions_is_rejected(tmp_path: Path) -> None:
    body = VALID.replace(
        'allowed_domains = ["example.com"]',
        'allowed_domains = ["example.com"]\nauto_authorize_subscriptions = true',
    )
    with pytest.raises(ConfigError, match="subscription_policy"):
        validate_config(_write(tmp_path, body))


def test_subscription_policy_config(tmp_path: Path) -> None:
    body = VALID.replace(
        'allowed_domains = ["example.com"]',
        'allowed_domains = ["example.com"]\n'
        'subscription_policy = "ignore"\n'
        "request_presence_subscription = true",
    )
    config = validate_config(_write(tmp_path, body))
    assert config.security.subscription_policy == "ignore"
    assert config.security.request_presence_subscription is True


def test_room_min_affiliation_validation(tmp_path: Path) -> None:
    body = (
        VALID
        + """
[[rooms]]
jid = "room@conference.example.com"
min_affiliation = "member"
"""
    )
    config = validate_config(_write(tmp_path, body))
    assert config.rooms[0].min_affiliation == "member"

    invalid = (
        VALID
        + """
[[rooms]]
jid = "room@conference.example.com"
min_affiliation = "guest"
"""
    )
    with pytest.raises(ConfigError):
        validate_config(_write(tmp_path, invalid))


def test_task_notify_if_away_fields(tmp_path: Path) -> None:
    body = (
        VALID
        + """
[[tasks]]
id = "reminder"
jid = "alice@example.com"
run_at = "2026-12-01T09:00:00Z"
prompt = "Remind me"
notify_if_away = true

[[rooms]]
jid = "room@conference.example.com"
nick = "Agent"

[[tasks]]
id = "room_reminder"
room_jid = "room@conference.example.com"
interval_seconds = 3600
prompt = "Room reminder"
notify_if_away = true
notify_jid = "alice@example.com"
notify_nick = "Alice"
"""
    )
    config = validate_config(_write(tmp_path, body))
    assert config.tasks[0].notify_if_away is True
    assert config.tasks[1].notify_jid == "alice@example.com"
    assert config.tasks[1].notify_nick == "Alice"


def test_room_presence_trigger_validation(tmp_path: Path) -> None:
    body = (
        VALID
        + """
[[rooms]]
jid = "room@conference.example.com"
nick = "Agent"

[[room_presence_triggers]]
id = "birthday"
room_jid = "room@conference.example.com"
nick = "Alice"
recurrence = "once"
start_at = "2026-12-01T06:00:00+00:00"
end_at = "2026-12-01T12:00:00+00:00"
prompt = "Congratulate {nick}"
"""
    )
    config = validate_config(_write(tmp_path, body))
    assert config.room_presence_triggers[0].nick == "Alice"

    invalid = (
        body.replace('recurrence = "once"', 'recurrence = "daily"')
        .replace('start_at = "2026-12-01T06:00:00+00:00"\n', "")
        .replace('end_at = "2026-12-01T12:00:00+00:00"\n', "")
    )
    with pytest.raises(ConfigError):
        validate_config(_write(tmp_path, invalid))


def test_task_pm_target_validation(tmp_path: Path) -> None:
    body = (
        VALID
        + """
[[rooms]]
jid = "room@conference.example.com"
nick = "Agent"

[[tasks]]
id = "pm_reminder"
room_jid = "room@conference.example.com"
pm_nick = "Alice"
run_at = "2026-12-01T09:00:00Z"
prompt = "Private reminder"
"""
    )
    config = validate_config(_write(tmp_path, body))
    assert config.tasks[0].pm_nick == "Alice"

    invalid = body.replace('pm_nick = "Alice"', 'pm_occupant_id = "abc"')
    with pytest.raises(ConfigError):
        validate_config(_write(tmp_path, invalid))


def test_email_skill_config_validation(tmp_path: Path) -> None:
    bad = VALID + '\n[skills.email]\nconfirm_send = "yes"\n'
    with pytest.raises(ConfigError, match="confirm_send"):
        validate_config(_write(tmp_path, bad))
    bad = VALID + "\n[skills.email]\nmax_recipients = 0\n"
    with pytest.raises(ConfigError, match="max_recipients"):
        validate_config(_write(tmp_path, bad))
    good = VALID + "\n[skills.email]\nconfirm_send = false\nmax_recipients = 5\n"
    config = validate_config(_write(tmp_path, good))
    assert config.skills.email["max_recipients"] == 5
