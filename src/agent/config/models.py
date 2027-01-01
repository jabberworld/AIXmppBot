"""Pydantic configuration models.

The configuration surface is intentionally declarative and validated on load.
Environment variables are expanded before parsing (see :mod:`agent.config.loader`).
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator


class XMPPConfig(BaseModel):
    """Connection settings for either C2S or component mode."""

    mode: Literal["c2s", "component"] = "c2s"

    # C2S
    jid: str = ""
    password: str = ""

    # Component (XEP-0114)
    component_jid: str = ""
    secret: str = ""

    # Shared transport
    host: str = ""
    port: int = 0
    starttls: bool = True
    verify_tls: bool = True
    resource: str = "ai-agent"
    nickname: str = "AI-Agent"

    # Reconnection
    reconnect: bool = True
    reconnect_max_seconds: float = 300.0
    reconnect_base_seconds: float = 1.0

    # Keepalive / timeouts
    connection_timeout: float = 30.0
    keepalive_interval: float = 60.0
    keepalive_timeout: float = 20.0

    def effective_jid(self) -> str:
        """Return the JID this transport authenticates as."""
        return self.component_jid if self.mode == "component" else self.jid


class SecurityConfig(BaseModel):
    """Authorization and safety policy."""

    allowed_jids: list[str] = Field(default_factory=list)
    allowed_domains: list[str] = Field(default_factory=list)
    allow_wildcard: bool = False

    dev_command_jids: list[str] = Field(default_factory=list)
    allow_raw_xml: bool = False

    #: Roster subscription policy:
    #: ``approve_allowed`` confirms allowlisted senders and rejects others;
    #: ``ignore`` leaves requests unanswered; ``reject_all`` rejects everyone.
    subscription_policy: Literal["approve_allowed", "ignore", "reject_all"] = "approve_allowed"
    #: After approving an incoming subscription, request the contact's presence
    #: (only after an incoming request, never proactively). Needed for DM
    #: presence triggers; the contact must accept the reciprocal request.
    request_presence_subscription: bool = False

    require_tls: bool = True

    confirmations: dict[str, bool] = Field(default_factory=dict)

    @field_validator(
        "allowed_jids",
        "allowed_domains",
        "dev_command_jids",
        mode="before",
    )
    @classmethod
    def _coerce_entries(cls, value: object) -> list[str]:
        """Accept either a TOML list or a comma-separated string.

        The string form lets values come from environment variables, e.g.
        ``dev_command_jids = "${ADMIN_JIDS:-}"`` with
        ``ADMIN_JIDS=alice@example.com,bob@example.com``.
        """
        if isinstance(value, str):
            items = value.replace("\n", ",").split(",")
        elif isinstance(value, (list, tuple, set)):
            items = [str(item) for item in value]
        else:
            return []
        return [item.strip().lower() for item in items if item.strip()]


class RoomConfig(BaseModel):
    """Per-room MUC behaviour."""

    jid: str
    nick: str = "AI-Agent"
    activation: Literal["ignore", "address", "mention", "all"] = "address"
    aliases: list[str] = Field(default_factory=list)
    history_token_budget: int = 80000

    #: Optional per-room allowlist. Non-empty is authoritative; empty falls
    #: through to ``restrict_to_allowed_jids`` or the affiliation policy.
    allowed_jids: list[str] = Field(default_factory=list)

    #: When true, only senders whose real JID is in an allowlist may use the
    #: bot; anonymous occupants (their real JID hidden by the server) are
    #: ignored. Default false: access follows ``min_affiliation`` unless a
    #: per-room allowlist is set.
    restrict_to_allowed_jids: bool = False

    #: Minimum MUC affiliation required when no allowlist mode is active.
    #: ``member`` (default) excludes guests (``none``); ``none`` allows any
    #: occupant, while ``admin``/``owner`` restrict further. Bot administrators
    #: always bypass this check.
    min_affiliation: Literal["none", "member", "admin", "owner"] = "member"

    password: str = ""

    #: Optional per-room permission overrides, keyed by room action (e.g.
    #: ``reset_session``, ``manage_persona``, ``change_mode``). Values are MUC
    #: roles (``owner``, ``admin``, ``member``). Unset actions default to the
    #: room owner; bot administrators are always allowed.
    permissions: dict[str, list[str]] = Field(default_factory=dict)


class SubAgentConfig(BaseModel):
    model: str = ""
    persona: str = ""
    skills: list[str] = Field(default_factory=list)
    max_tokens: int = 4096
    max_tool_rounds: int = 6
    description: str = ""

    @field_validator("max_tokens")
    @classmethod
    def _positive_tokens(cls, value: int) -> int:
        if value <= 0:
            raise ValueError("max_tokens must be positive")
        return value

    @field_validator("max_tool_rounds")
    @classmethod
    def _non_negative_rounds(cls, value: int) -> int:
        if value < 0:
            raise ValueError("max_tool_rounds must be non-negative")
        return value


class LLMTierConfig(BaseModel):
    """Model identifiers per capability tier (``provider:model``)."""

    light: str = ""
    standard: str = ""
    heavy: str = ""
    vision: str = ""


class LLMConfig(BaseModel):
    provider: Literal["openai", "anthropic", "ollama"] = "openai"
    base_url: str = ""
    api_key: str = ""
    model: str = ""
    max_tokens: int = 8192
    temperature: float = 0.7
    request_timeout: float = 120.0

    tiers: LLMTierConfig = Field(default_factory=LLMTierConfig)
    agents: dict[str, SubAgentConfig] = Field(default_factory=dict)

    dm_history_token_budget: int = 50000
    muc_history_token_budget: int = 80000

    system_prompt: str = ""


class AgentConfig(BaseModel):
    """Core agent-loop behaviour."""

    max_tool_rounds: int = 10
    name: str = "AI Agent"
    identity_file: str = ""
    #: UI language for command replies and generated prompts ("en" or "ru").
    language: str = "en"
    #: IANA timezone for scheduling and the system prompt (empty = server TZ).
    timezone: str = ""


class QuotaConfig(BaseModel):
    enabled: bool = False
    daily_tokens: int = 100000
    per_user_daily_tokens: int = 20000
    on_exceed: Literal["reject", "fallback_light"] = "reject"


class ModelPrice(BaseModel):
    input_per_million: float = 0.0
    output_per_million: float = 0.0


class CostConfig(BaseModel):
    enabled: bool = False
    models: dict[str, ModelPrice] = Field(default_factory=dict)


class TaskConfig(BaseModel):
    """A scheduled proactive task (SPEC §36)."""

    id: str
    prompt: str
    jid: str = ""
    room_jid: str = ""
    schedule: str = ""
    interval_seconds: int = 0
    run_at: str = ""
    timezone: str = ""
    #: Queue a missed-reminder notification if the creator/recipient was away
    #: when this task fired. Explicit opt-in; default false.
    notify_if_away: bool = False
    #: For config-defined room tasks: the JID whose presence determines
    #: "away" and who receives the in-room notification.
    notify_jid: str = ""
    #: Optional nick to mention for ``notify_jid`` in a room.
    notify_nick: str = ""
    #: Private MUC-PM target: room_jid + nick, addressed through the room.
    pm_nick: str = ""
    pm_occupant_id: str = ""
    enabled: bool = True

    @field_validator("id", "prompt")
    @classmethod
    def _non_empty(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be empty")
        return value


class PresenceTriggerConfig(BaseModel):
    """Proactive DM action on a contact's presence transition (SPEC §39)."""

    id: str
    jid: str
    event: Literal["online", "offline"] = "online"
    prompt: str
    enabled: bool = True

    @field_validator("id", "jid", "prompt")
    @classmethod
    def _non_empty(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be empty")
        return value


class RoomPresenceTriggerConfig(BaseModel):
    """A proactive action when an occupant joins a MUC room."""

    id: str
    room_jid: str
    event: Literal["join"] = "join"
    jid: str = ""
    nick: str = ""
    min_affiliation: Literal["none", "member", "admin", "owner"] = "none"
    recurrence: Literal["once", "daily", "weekly"] = "once"
    start_at: str = ""
    end_at: str = ""
    window_start: str = ""
    window_end: str = ""
    weekdays: list[str] = Field(default_factory=list)
    valid_from: str = ""
    valid_until: str = ""
    timezone: str = ""
    prompt: str
    enabled: bool = True

    @field_validator("id", "room_jid", "prompt")
    @classmethod
    def _non_empty(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be empty")
        return value

    @field_validator("weekdays")
    @classmethod
    def _weekdays(cls, values: list[str]) -> list[str]:
        allowed = {"mon", "tue", "wed", "thu", "fri", "sat", "sun"}
        normalized = [value.strip().lower()[:3] for value in values if value.strip()]
        if any(value not in allowed for value in normalized):
            raise ValueError("weekdays must be mon..sun")
        return normalized


class WebhookRouteConfig(BaseModel):
    """One inbound webhook route (SPEC §37)."""

    id: str
    secret: str
    jid: str = ""
    room_jid: str = ""
    prompt: str = "Process this webhook event."
    enabled: bool = True

    @field_validator("id", "secret", "prompt")
    @classmethod
    def _non_empty(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be empty")
        return value


class WebhooksConfig(BaseModel):
    enabled: bool = False
    host: str = "127.0.0.1"
    port: int = 8080
    max_body_bytes: int = 65536
    rate_limit_per_minute: int = 30
    routes: list[WebhookRouteConfig] = Field(default_factory=list)


class McpServerConfig(BaseModel):
    id: str
    command: str
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    allowed_tools: list[str] = Field(default_factory=list)
    max_output_chars: int = 12000
    timeout_seconds: float = 30.0

    @field_validator("id", "command")
    @classmethod
    def _non_empty(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be empty")
        return value


class McpConfig(BaseModel):
    enabled: bool = False
    servers: list[McpServerConfig] = Field(default_factory=list)


class PubSubSubscriptionConfig(BaseModel):
    id: str
    node: str
    service: str = ""
    jid: str = ""
    room_jid: str = ""
    prompt: str = "Process this PubSub event."
    enabled: bool = True

    @field_validator("id", "node", "prompt")
    @classmethod
    def _non_empty(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be empty")
        return value


class PepConfig(BaseModel):
    enabled: bool = False
    allowed_jids: list[str] = Field(default_factory=list)
    event_types: list[Literal["mood", "activity", "tune", "location"]] = Field(default_factory=list)
    jid: str = ""
    room_jid: str = ""
    prompt: str = "Process this PEP event."


class PubSubConfig(BaseModel):
    subscriptions: list[PubSubSubscriptionConfig] = Field(default_factory=list)
    pep: PepConfig = Field(default_factory=PepConfig)


class DeferredConfig(BaseModel):
    enabled: bool = True
    max_attempts: int = 5
    base_delay_seconds: float = 30.0
    max_delay_seconds: float = 3600.0
    retention_days: int = 7
    tick_seconds: float = 15.0


class PersonaConfig(BaseModel):
    allow_user_personas: bool = True
    max_user_personas: int = 5
    default_persona: str = "general-assistant"


class AttachmentsConfig(BaseModel):
    enabled: bool = True
    max_size_mb: int = 25
    download_timeout: float = 30.0
    temp_dir: str = ""
    max_image_size_mb: int = 10
    max_images_per_message: int = 4
    image_timeout: float = 15.0
    image_max_redirects: int = 3
    image_max_dimension: int = 1568
    allow_private: bool = False


class SkillsConfig(BaseModel):
    """Root skill settings; individual skill tables are nested mappings."""

    enabled: list[str] = Field(default_factory=list)
    web_search: dict[str, Any] = Field(default_factory=dict)
    github: dict[str, Any] = Field(default_factory=dict)
    ttrss: dict[str, Any] = Field(default_factory=dict)
    nextcloud: dict[str, Any] = Field(default_factory=dict)
    email: dict[str, Any] = Field(default_factory=dict)
    http_upload: dict[str, Any] = Field(default_factory=dict)
    url_fetch: dict[str, Any] = Field(default_factory=dict)
    render: dict[str, Any] = Field(default_factory=dict)
    #: Declarative read-only REST skills keyed by id (``[skills.rest.<id>]``).
    rest: dict[str, Any] = Field(default_factory=dict)

    #: Per-skill capability policy. When set for a skill, it is authoritative
    #: and replaces that skill's declared capabilities (SPEC §31). Example::

    #:     [skills.capabilities.github]
    #:     network = ["api.github.com:443"]
    #:     credential = ["github-token"]
    capabilities: dict[str, dict[str, list[str]]] = Field(default_factory=dict)


class MemoryConfig(BaseModel):
    #: Maximum memory entries injected into the system prompt.
    prompt_entries: int = 50
    #: Maximum entries returned by memory_recall / search.
    recall_limit: int = 200

    @field_validator("prompt_entries", "recall_limit")
    @classmethod
    def _positive(cls, value: int) -> int:
        if value <= 0:
            raise ValueError("must be positive")
        return value


class MamConfig(BaseModel):
    """XEP-0313 Message Archive Management sync and local archive settings."""

    enabled: bool = False
    dm: bool = True
    fulltext_search: bool = True
    debug: bool = False
    backfill_days: int = 365
    backfill_max_messages: int = 2000
    sync_on_activity: bool = True
    sync_interval_seconds: int = 300
    initial_days: int = 30
    page_size: int = 50
    max_messages_per_sync: int = 500
    request_timeout: float = 20.0
    bootstrap_context_messages: int = 30
    max_message_chars: int = 12000
    rooms: list[str] = Field(default_factory=list)

    @field_validator("rooms")
    @classmethod
    def _normalise_rooms(cls, value: list[str]) -> list[str]:
        return [item.strip().lower() for item in value if str(item).strip()]


class StorageConfig(BaseModel):
    backend: Literal["filesystem", "sqlite"] = "filesystem"
    data_dir: str = "data"
    #: SQLite database path relative to data_dir (used when backend="sqlite").
    database: str = "state/agent.db"


class LoggingConfig(BaseModel):
    level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    json_logs: bool = False
    #: Session log path; empty disables file logging. Relative to the working dir.
    file: str = "logs/agent.log"


class AppConfig(BaseModel):
    """Top-level validated configuration."""

    xmpp: XMPPConfig = Field(default_factory=XMPPConfig)
    security: SecurityConfig = Field(default_factory=SecurityConfig)
    agent: AgentConfig = Field(default_factory=AgentConfig)
    llm: LLMConfig = Field(default_factory=LLMConfig)
    quotas: QuotaConfig = Field(default_factory=QuotaConfig)
    deferred: DeferredConfig = Field(default_factory=DeferredConfig)
    webhooks: WebhooksConfig = Field(default_factory=WebhooksConfig)
    pubsub: PubSubConfig = Field(default_factory=PubSubConfig)
    mcp: McpConfig = Field(default_factory=McpConfig)
    costs: CostConfig = Field(default_factory=CostConfig)
    personas: PersonaConfig = Field(default_factory=PersonaConfig)
    attachments: AttachmentsConfig = Field(default_factory=AttachmentsConfig)
    skills: SkillsConfig = Field(default_factory=SkillsConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    memory: MemoryConfig = Field(default_factory=MemoryConfig)
    mam: MamConfig = Field(default_factory=MamConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)

    rooms: list[RoomConfig] = Field(default_factory=list)
    tasks: list[TaskConfig] = Field(default_factory=list)
    presence_triggers: list[PresenceTriggerConfig] = Field(default_factory=list)
    room_presence_triggers: list[RoomPresenceTriggerConfig] = Field(default_factory=list)

    def redacted(self) -> dict[str, Any]:
        """Return a JSON-safe view with secrets removed (for logs/startup)."""
        data = self.model_dump()
        for section in ("xmpp", "llm", "security"):
            block = data.get(section)
            if not isinstance(block, dict):
                continue
            for key in ("password", "secret", "api_key"):
                if block.get(key):
                    block[key] = "***"
        return data
