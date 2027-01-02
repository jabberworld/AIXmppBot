# XMPP AI Agent

An XMPP-native AI agent written in Python, built on [Slixmpp](https://slixmpp.readthedocs.io/) 1.10.0.
Architecturally inspired by ProcessOne's Fluux Agent, but implemented natively in Python.

The agent connects to an XMPP server as a normal account (C2S) or as an XEP-0114
component, answers direct messages and group-chat mentions, runs an LLM agentic
loop with tools, and persists per-user / per-room history and memory.

> **Status: Phases 1–2 implemented, Phase 3 nearly complete** (capabilities,
> confirmations, prompt-injection hardening, quotas, cost tracking, read-only
> GitHub/REST), Phase 4 (proactivity) and Phase 5 sub-agents. The specification
> this project is built against lives in [`SPEC.md`](SPEC.md). A detailed,
> continuously updated feature guide is in [`docs/GUIDE.md`](docs/GUIDE.md).

## Features

### Phase 1 — Foundation

- **C2S transport** with STARTTLS, SASL (PLAIN / SCRAM), resource binding and
  automatic reconnect with exponential backoff.
- **XEP-0114 component transport**, exposing the same runtime interface as C2S.
- **Direct messages** with per-JID session isolation.
- **MUC (XEP-0045)** join/rejoin, occupant tracking, per-room isolation and
  `ignore`/`address`/`mention`/`all` activation modes. `address` is the default:
  the message must start with the bot nick/alias + `:` or `,`. Access defaults
  to room `min_affiliation = "member"` (guests/`none` excluded); per-room
  `allowed_jids` or `restrict_to_allowed_jids` can override this. Bot
  administrators always bypass room access checks. Runtime room settings are
  changed with `/settings` and `/set`.
- **XEP-0085 chat states** (`composing` / `active` / `paused`).
- **XEP-0394 message markup**: the assistant's Markdown (`**bold**`, `*italic*`,
  `` `code` ``, `~~deleted~~`, fenced code blocks, lists, quotes) is sent as a
  plain `<body>` plus a `urn:xmpp:markup:0` element, so clients render
  formatting without XHTML-IM's spoofing/injection risks.
- **XEP-0071 XHTML-IM**: the same content is also sent as `<html/>`, because
  popular clients (Conversations, Monocles) render XHTML-IM but not XEP-0394.
  Clients that support neither still see clean plain text: tables are flattened,
  HTML tags and Markdown artifacts (`#`, `|`) are stripped, and all text is
  HTML-escaped.
- **Presence tracking** and a transport-agnostic presence event.
- **Agentic loop**: LLM → tool → result → LLM, with a bounded tool-round limit
  and error isolation (a failing skill becomes a tool result, never a crash).
- **LLM abstraction**: OpenAI-compatible, Anthropic, Ollama; `provider:model`
  tiering (`light` / `standard` / `heavy` / `vision`).
- **Security first**: JID / domain / room allowlists, capability checks,
  confirmation policy hooks, prompt-injection detection, credential redaction.
- **Memory**: `memory_store` / `memory_recall` skills with strict per-user
  isolation; secrets are refused.
- **Sessions**: JSONL transcripts per scope, token-budgeted context assembly.
- **Slash commands** intercepted before the LLM, with localised replies
  (`[agent] language = "en" | "ru"`; catalogs in `src/agent/i18n/locales/`).
- **CLI** with `--config`, `--check-config` and `--version`.

### Phase 3 — Advanced tools

- **Per-skill capabilities**: each skill runs with its own granted capabilities
  (declared by the skill or narrowed by `[skills.capabilities.<name>]`). Network
  access checks the target `host:port`; credential access checks the credential
  name — a skill cannot reach a host or read a secret it was not granted.
- **Confirmations**: destructive skills listed in `[security.confirmations]`
  require an explicit `yes`/`no` from the requesting user before running, with a
  TTL and per-scope isolation (DM and MUC).
- **Prompt-injection hardening** on skill output and credential redaction on all
  tool results.
- **Token quotas**: SQLite-backed daily global and per-user budgets, enforced
  before each model call; `on_exceed` can reject the turn or fall back to the
  light model tier. `/usage` shows today's usage.
- **Read-only GitHub**: repositories, issues, pull requests, commits and
  repository search via `api.github.com`. The token is resolved through the
  credential guard and responses are fenced as untrusted data. Write operations
  are intentionally not implemented.
- **Declarative REST skills**: fixed read-only GET endpoints configured under
  `[skills.rest.<id>]`, with declared network/credential grants and validated
  parameter placeholders. JIRA and Front are shipped as configuration examples;
  no generated code or arbitrary URLs.
- **Cost tracking**: optional `[costs]` prices per model (USD per 1M tokens)
  recorded alongside token usage in the SQLite ledger; `/cost` shows today's
  spend.

### Phase 5 — Agent architecture

- **Sub-agents**: `[llm.agents.<id>]` with their own model/persona/skills/budget;
  `spawn_agent` is capped at depth 1 and returns a fenced result.
- **MCP bridge** (optional `.[mcp]`): stdio MCP tools become allowlisted
  skills with timeout, output cap, redaction and untrusted fencing.
- **Discovery/protocol scaffolding**: `urn:fluux:agent:0` is advertised via
  disco#info and request/capability shapes exist; federation is not implemented.

### Phase 4 — Proactivity

- **Scheduled tasks**: `[[tasks]]` with a cron expression, `interval_seconds`
  or one-shot `run_at`; results are delivered to a DM or a configured room.
  `[agent].timezone`/per-task `timezone` make cron and naive times zone-aware.
  `next_run`/`last_run` persist in `data/state/scheduler.json` (or SQLite), and
  a missed run is executed once after a restart. Targets must be authorized.
  Users can also create/list/delete tasks from chat via the `schedule_task`
  tool or `/tasks`; room use requires the `schedule_tasks` role (owner/admin by
  default), with definitions persisted in SQLite or `dynamic_tasks.json`.
  Explicit `notify_if_away` tasks queue missed-reminder notifications when the
  creator/recipient is away and deliver them on their next presence in the
  original channel.
- **Presence triggers**: configurable `[[presence_triggers]]` run a prompt when
  an authorized contact goes online/offline (only real transitions; initial
  presence after startup just records state). MUC occupancy is tracked for
  missed-reminder delivery. Room-presence triggers support one-shot, daily and
  weekly join windows and are manageable via `room_presence_trigger`/`/triggers`.
  MUC private messages use `room/nick` addressing, XEP-0421 identity when
  available, isolated PM memory and private/public task visibility.
- **Tiny Tiny RSS**: per-user DM and per-room PM connections, password onboarding
  via a non-LLM secret step, feeds/categories/digests, feed mutations and
  polling watches with room/PM/DM delivery (`[skills.ttrss]`).
  `room_presence_lookup`/`/lastseen` answers when a participant was last in the
  current room.
- **Nextcloud diagnostics & provisioning**: stateless cookie-free HTTP, OCS
  credential validation, `doctor` endpoint matrix (status, OCS, Notes, DAV),
  safe HTTP error details/debug logs, detected rejected stored credentials, and CLI
  `--set-nextcloud-secret` via stdin or a 0600 file (no password tool args).
- **Nextcloud access policy**: per-room `none`/`read`/`full` levels for
  contacts, calendar, tasks and notes, with XEP-0317 Hats grants and an
  admin/owner tool (`nextcloud` `set_access`/`list_access`/`reset_access`);
  public rooms can opt in to the shared room account via `set_public_access`
  while setup, status and access management remain PM-only.
- **Nextcloud Notes**: list/get/search/create/update/delete text notes and
  categories through the Notes REST API, ETag conflict handling and localized
  errors, scoped to DM, PM and opted-in public rooms with read/write
  permissions (`[skills.nextcloud]`).
- **Nextcloud**: per-user DM and shared per-room CardDAV/CalDAV connections
  (usable from PM and, when explicitly enabled, public rooms) with secure
  app-password onboarding, contact CRUD, contact-birthday reminders via the
  scheduler, `VEVENT`/`VTODO` CRUD, RRULE recurrence and polling reminders for
  items with explicit `VALARM` (`[skills.nextcloud]`).
- **MAM history archive**: XEP-0313 sync for DMs and explicitly allowed rooms,
  scope-isolated local archive (SQLite or JSONL), `history_recall` search tool,
  bootstrap from MAM for empty sessions, `/new`/`/forget` handling, and
  capability-gated XEP-0431 server full-text search via `mam_search` with
  structured no-hit/fallback statuses, coverage reporting and backward backfill.
- **Email (IMAP/POP3/SMTP)**: per-user DM and shared per-room accounts with
  app-password onboarding, mailbox reading/digest, safe SMTP send/reply with
  inline text attachments, new-mail watches, reply tracking, optional public
  room use, per-resource `inbox`/`send` access levels and confirmation for
  interactive sends (`[skills.email]`).
- **Deferred delivery**: proactive messages that fail while XMPP is offline are
  retried from `data/state/deferred.json` with exponential backoff.
- **Webhooks**: optional `POST /webhook/<id>` with HMAC-SHA256, body/rate
  limits and deferred agent processing (`.[webhooks]` extra).
- **PubSub/PEP**: configured PubSub subscriptions and opt-in PEP event types
  are turned into deferred agent turns.
- **Advanced MUC**: room subject changes and invitations, with incoming invites
  forwarded to bot admins instead of auto-joining. Moderation is staged.

### Phase 2 — Memory + Skills

- **Web search** (`web_search`) with Tavily and Perplexity providers; results are
  fenced as untrusted external data.
- **HTTP Upload** (`upload_text_file`): generated UTF-8 text files are uploaded
  via XEP-0363 and delivered as XEP-0066 OOB attachments; SSRF-checked PUT,
  size/content-type/filename limits, secret refusal and localized error reasons
  (`[skills.http_upload]`).
- **Schematic and diagram rendering** (`render_schematic`, `render_diagram`):
  model-written schemdraw code runs in a `bwrap` (bubblewrap) sandbox with an
  import whitelist, no network, `prlimit`/`timeout` limits and per-render
  workdir cleanup; declarative Graphviz DOT is sanitized before `dot`. Both
  render PNG to white-background images, upload them via XEP-0363 and return a
  link with dimensions, size and per-session cache (`[skills.render]`, optional
  `[render]` extra, Graphviz `dot`, bubblewrap; SVG staged for later).
- **URL fetch** (`url_fetch`) with SSRF protection (private/loopback/link-local
  and cloud-metadata addresses blocked, redirects re-validated per hop), size
  limits and HTML→text extraction; image URLs can feed transient vision input.
- **Attachments** (XEP-0066 OOB): images (PNG/JPEG/GIF/WebP/BMP/TIFF by magic
  bytes, EXIF-stripped and resized) → transient vision data URLs only for an
  active `tier = "vision"` persona with `[llm.tiers].vision`; text/JSON/XML →
  text, PDF → text (via optional `pypdf`); temp files cleaned after each turn.
- **Image input**: requires optional extra `pip install -e ".[vision]"`
  (Pillow); images are never cached on disk, archived, logged or persisted in
  session context.
- **Personas**: directory-based definitions with per-user resolution
  (`user → user-persona → global persona → global`), `/persona` commands,
  create/delete, per-user isolation and configurable limits.
- **Context compaction**: when a transcript exceeds its token budget, the oldest
  events are folded into an LLM-generated summary that preserves facts,
  decisions, preferences, tool results and MUC authorship.
- **Long-term memory injection** into the system prompt.

## Architecture

XMPP is treated purely as transport. The runtime core has no Slixmpp imports.

```
XMPP server
   │  Slixmpp
   ▼
xmpp/            transport (C2S | component)
   │  MessageEvent / MUCMessageEvent / PresenceEvent
   ▼
runtime/         authorization → sessions → commands → agentic loop
   │
   ├─ security/  authorization, capabilities, injection, credentials
   ├─ llm/       router + OpenAI / Anthropic / Ollama clients
   ├─ skills/    registry + JSON Schema validation + built-ins
   └─ memory/    JSONL sessions, Markdown memory, context budgeting
```

See [`SPEC.md`](SPEC.md) §1.2 and §55 for the full target architecture.

## Requirements

- Python **3.12 – 3.13**. Slixmpp 1.10.0 ships a Rust extension that does not
  yet build on Python 3.14; use 3.13 or earlier.
- An XMPP account (or component registration) and an LLM API key (or a local
  Ollama server).

## Installation

```bash
python3.13 -m venv .venv
.venv/bin/pip install -e ".[dev]"
```

Optional extras: `.[ollama]`, `.[mcp]`, `.[rag]`, `.[vision]`, `.[render]`,
`.[webhooks]`. Rendering diagrams also requires the system Graphviz package
(`dot`); schemdraw rendering requires `bubblewrap`, `prlimit`/`timeout`,
unprivileged user namespaces and either the agent's venv (auto-detected and
mounted read-only at `/opt/render-venv`) or system `python3` with
`schemdraw[matplotlib]`.

## Configuration

Copy the example and fill in values. Secrets are referenced through
environment variables using `${VAR}` or `${VAR:-default}` expansion.

```bash
cp config/agent.toml.example config/agent.toml
```

```toml
[xmpp]
mode = "c2s"
jid = "${XMPP_JID}"
password = "${XMPP_PASSWORD}"
starttls = true
verify_tls = true

[security]
# Lists accept a TOML array or a comma-separated string from the environment.
allowed_jids = "${ALLOWED_JIDS:-}"
allowed_domains = "${ALLOWED_DOMAINS:-example.com}"
dev_command_jids = "${ADMIN_JIDS:-}"   # bot administrators

[llm]
provider = "openai"
base_url = "${LLM_BASE_URL:-https://api.openai.com/v1}"
api_key = "${LLM_API_KEY}"
model = "gpt-4o-mini"
```

A local Ollama setup uses the same file:

```toml
[llm]
provider = "ollama"
base_url = "http://127.0.0.1:11434"
model = "qwen3"
```

Validate without starting the agent:

```bash
XMPP_JID=... XMPP_PASSWORD=... LLM_API_KEY=... \
  python -m agent --config config/agent.toml --check-config
```

### Environment variables

| Variable | Purpose |
| --- | --- |
| `XMPP_JID`, `XMPP_PASSWORD` | C2S credentials |
| `XMPP_COMPONENT_SECRET` | Component secret |
| `ALLOWED_JIDS`, `ALLOWED_DOMAINS` | Authorization allowlists (comma-separated) |
| `ADMIN_JIDS` | Bot administrators who may run developer commands (comma-separated) |
| `LLM_API_KEY`, `LLM_BASE_URL` | LLM provider |
| `TAVILY_API_KEY` | Web search (Phase 2) |
| `GITHUB_TOKEN` | GitHub skill (Phase 3) |

## Running

```bash
python -m agent --config config/agent.toml
```

Logs go to `logs/agent.log`; the previous session is kept as
`logs/agent.log.1` (set `[logging].file = ""` to disable file logging).

Storage defaults to `filesystem` for backward compatibility. For new
deployments set `[storage] backend = "sqlite"` and run
`python -m agent --migrate-storage` once before switching an existing install.

The agent prints a startup summary (never secrets) and connects. On disconnect,
Slixmpp reconnects with exponential backoff and the agent rejoins configured
rooms automatically.

### systemd

A ready unit file lives at [`aixmppbot.service`](aixmppbot.service). It runs as
`aixmppbot:aixmppbot` from `/service/aixmppbot/AIXmppBot`, writes to the journal,
and caps memory at 300 MB (`MemoryMax=300M`).

```bash
sudo install -m 0644 aixmppbot.service /etc/systemd/system/aixmppbot.service
sudo systemctl daemon-reload
sudo systemctl enable --now aixmppbot
journalctl -u aixmppbot -f
```

The application itself loads `.env` from the working directory, so no
`EnvironmentFile` is required. Ensure `data/` and `logs/` are writable by the
service user.

## Slash commands

| Command | Effect |
| --- | --- |
| `/new`, `/reset` | Start a fresh session |
| `/forget` | Clear session and long-term memory |
| `/status` | Agent and session status |
| `/ping` | Connectivity check |
| `/help` | Command list |
| `/persona` | Show the active persona |
| `/persona list` | List available personas |
| `/persona <name>` | Switch persona |
| `/persona reset` | Revert to the default persona |
| `/persona create\|delete` | Manage personas (user in DM, room in MUC) |
| `/skills` | List enabled skills |
| `/skill info <name>` | Show a skill's status, description and grants |
| `/skill enable\|disable <name>` | Admin: toggle a skill (persisted in `data/state/skills.json`) |
| `/usage` | Today's token usage (global + your own) |
| `/cost` | Today's model cost (global + your own) |
| `/ignore user@domain \| domain` | Admin (in DM): ignore a JID or domain everywhere |
| `/ignore Nick` (or `nick:Nick` / `@Nick`) | Room owner (inside the room): ignore a nick in this room |
| `/unignore <same>` | Remove an ignore entry |
| `/ignore` | Show the ignore list (room + global) |
| `/mode <mode>` | Room owner (or configured room role): change the bot's activation mode |
| `/settings` | Show mutable room settings available to you |
| `/set <key> <value>` | Change a mutable room setting |
| `/join <room> [nick] [ignore\|address\|mention\|all]` | Admin: join a public MUC room at runtime |
| `/leave [room]` | Admin: leave a room |
| `/rooms` | Admin: list active rooms |
| `/triggers` | List room-presence triggers |
| `/trigger delete <id>` | Delete a dynamic room trigger |
| `/lastseen <nick\|jid>` | When was a participant last in this room |
| `/permissions` | Show room permission roles |
| `/permission set\|reset <action> [roles]` | Owner: change room permission roles |
| `/debug`, `/context`, `/history`, `/tier`, `/usage` | Developer commands (JIDs in `ADMIN_JIDS`) |

Commands are handled before the LLM and are never forwarded as prompts.
`/join`, `/leave`, `/rooms` and developer commands require `ADMIN_JIDS`. In a
room, room-wide actions (`/new`, `/reset`, `/forget`, persona changes, `/mode`,
`/settings`, `/set` and nick ignore) are owner-only by default; bot admins are always allowed, and
`[rooms.permissions]` can grant an action to `admin` or `member`. Joined rooms
are persisted under `data/state/rooms.json` and rejoined automatically after a
restart or reconnect.

### Language

Command replies and generated prompts are localised. Set the language in the
config:

```toml
[agent]
language = "ru"   # "en" (default) or "ru"
```

Translations live in separate catalogs under `src/agent/i18n/locales/`
(`en.json`, `ru.json`). Add a new locale by copying a catalog and setting its
BCP-47 primary tag as the filename (e.g. `de.json`); unknown keys fall back to
English, and an unknown locale falls back to `en`.

## Data layout

```
data/memory/
  users/<jid>/
    history.jsonl
    memory.md
    sessions/
  rooms/<room-jid>/
    history.jsonl
    memory.md
```

Sessions are JSONL; memory is Markdown. All access is confined to the configured
data directory, and each JID / room can only read its own scope.

Secrets are supplied through the environment (`.env`); they are never committed
to the repository.

## Security model

Security is enabled by default and enforced before anything executes:

1. **Authorization** — JID, domain and per-room allowlists. Commands and skills
   are never offered to unauthorized senders.
2. **Capabilities** — each skill declares `network`, `filesystem`, `credential`,
   `schedule`, `state`, `xmpp`, and the runtime verifies them before execution.
3. **Prompt injection** — external content (web, files, tool results) is fenced
   and flagged; it can never override the system policy.
4. **Credentials** — secrets are redacted from logs, history and tool results.
5. **Confirmation** — destructive skills can require explicit confirmation
   before running.

The LLM is treated as untrusted: it may *propose* actions, but the runtime
performs schema validation, authorization, capability checks and confirmation.

## Development

```bash
# tests
.venv/bin/python -m pytest
.venv/bin/python -m pytest tests/test_agentic_loop.py::test_single_tool_round  # single test

# lint / format / types
.venv/bin/ruff check src tests
.venv/bin/ruff format src tests
.venv/bin/mypy
```

Tests must cover, at minimum: authorization, session and MUC isolation, skill
permissions, prompt injection, credential redaction, SSRF, quotas, confirmation,
the agentic loop and tool-round limit, reconnect, JSONL recovery and persona
isolation (see [`SPEC.md`](SPEC.md) §57).

## Personas

Personas are resolved per user (DM) **and per room** (MUC), each with its own
active persona and local persona definitions. Resolution order for each document
(first non-empty wins):

1. `<scope>/identity.md` (`data/memory/users/<jid>/` or `data/memory/rooms/<room>/`)
2. `<scope>/personas/<active>/identity.md`
3. `config/personas/<active>/identity.md` (and `data/personas/<active>/`)
4. a global document, if configured

A persona directory contains `persona.toml` plus optional `identity.md`,
`personality.md`, `instructions.md` and `context.md`. In a DM the `/persona`
command targets the user's personas; inside a room it targets the room's
personas. Both scopes are isolated from each other and limited by
`[personas] max_user_personas`.

Persona names may use any language (Latin, Cyrillic, Greek, ...): they accept
Unicode letters/digits plus `.`, `_` and `-`, are NFC-normalised and lowercased,
and cannot contain path separators.

### Creating personas from a prompt

Besides the `/persona create` command, the assistant can create personas itself:
ask it in natural language, e.g.

```
Create a persona called code-reviewer — a strict reviewer that flags insecure code.
```

The model writes the role documents and calls the `persona_create` tool, which
persists them in the caller's scope and activates the new persona. As with every
skill, the runtime validates the arguments and the write; the model never
touches the filesystem directly. `persona_create` is always offered to the model,
even under a persona whose `skills` list would otherwise hide it.

## License

MIT
