# AIXmppBot — подробное руководство

Этот документ — live-руководство по реализованным возможностям проекта. Он
обновляется в том же коммите, что и соответствующая функция.

Статусы:

- ✅ — реализовано и покрыто тестами;
- 🚧 — запланировано/начато, но ещё не работает;
- 🧪 — экспериментально, может измениться.

> Последнее обновление: 2026-11-27.

## Содержание

1. [Быстрый старт](#быстрый-старт)
2. [Архитектура](#архитектура)
3. [Матрица возможностей](#матрица-возможностей)
4. [XMPP-транспорт](#xmpp-транспорт)
5. [Сообщения и форматирование](#сообщения-и-форматирование)
6. [Команды и права](#команды-и-права)
7. [Personas](#personas)
8. [Сессии и память](#сессии-и-память)
9. [LLM и модели](#llm-и-модели)
10. [Skills](#skills)
11. [Безопасность](#безопасность)
12. [Квоты и стоимость](#квоты-и-стоимость)
13. [Планировщик и presence](#планировщик-и-presence)
14. [Отложенные задачи](#отложенные-задачи)
15. [Webhooks](#webhooks)
16. [PubSub/PEP](#pubsubpep)
17. [Advanced MUC](#advanced-muc)
18. [Эксплуатация](#эксплуатация)
19. [Тесты](#тесты)
20. [Дорожная карта](#дорожная-карта)

## Быстрый старт

Требования: Python 3.12–3.13, XMPP-аккаунт (или компонент), LLM-провайдер.

```bash
python3.13 -m venv .venv
.venv/bin/pip install -e ".[dev]"

cp config/agent.toml.example config/agent.toml
# заполните JID/пароль/ключ LLM через .env или config/agent.toml

python -m agent --config config/agent.toml --check-config
python -m agent --config config/agent.toml
```

Секреты лучше хранить в `.env` (файл в `.gitignore`) и ссылаться на них в TOML:

```toml
[xmpp]
jid = "${XMPP_JID}"
password = "${XMPP_PASSWORD}"

[llm]
api_key = "${LLM_API_KEY}"
```

Опциональные extras: `.[ollama]`, `.[mcp]`, `.[rag]`, `.[postgres]`,
`.[webhooks]`.

## Архитектура

```text
XMPP server
   │ Slixmpp
   ▼
xmpp/          транспорт: C2S | component, MUC, presence, OOB, markup
   │ MessageEvent / MUCMessageEvent / PresenceEvent
   ▼
app.py         единственный мост transport ↔ runtime, доставка ответов
   │
runtime/       авторизация → сессии → команды → agentic loop
   ├─ security/  allowlist, capabilities, confirmations, SSRF, injection
   ├─ llm/       router + OpenAI/Anthropic/Ollama
   ├─ skills/    registry + JSON Schema + built-ins + REST
   ├─ memory/    JSONL sessions, Markdown memory, compaction
   ├─ quotas/    SQLite usage ledger, лимиты, стоимость
   └─ scheduler/ cron/interval/one-shot + persisted state
```

Ключевое правило: XMPP — только транспорт. `runtime/`, `llm/`, `skills/`,
`memory/`, `security/` не импортируют Slixmpp.

## Матрица возможностей

| Возможность | Статус | Где настраивается |
| --- | --- | --- |
| C2S, STARTTLS, SASL, reconnect | ✅ | `[xmpp]` |
| XEP-0114 component | ✅ | `[xmpp]` |
| DM + MUC (mention/all) | ✅ | `[xmpp]`, `[[rooms]]` |
| Chat states XEP-0085 | ✅ | автоматически |
| Markup XEP-0394 + XHTML-IM | ✅ | автоматически |
| OOB-вложения | ✅ | `[attachments]` |
| Авторизация JID/домен/комната | ✅ | `[security]`, `[[rooms]]` |
| Команды до LLM | ✅ | — |
| Personas (DM и комнаты) | ✅ | `[personas]`, `data/personas` |
| Сессии JSONL + компакция | ✅ | `[llm]` бюджеты |
| Память (user/room) | ✅ | `data/memory` |
| OpenAI/Anthropic/Ollama | ✅ | `[llm]` |
| Tiers / vision | ✅ | `[llm.tiers]` |
| web_search, url_fetch | ✅ | `[skills.web_search]` |
| GitHub read-only | ✅ | `[skills.github]` |
| Declarative REST (GET) | ✅ | `[skills.rest.<id>]` |
| Capabilities + confirmations | ✅ | `[skills.capabilities.*]`, `[security.confirmations]` |
| Prompt-injection hardening | ✅ | — |
| SSRF-защита | ✅ | — |
| Redaction секретов | ✅ | `.env` / config |
| Квоты токенов | ✅ | `[quotas]` |
| Учёт стоимости | ✅ | `[costs]` |
| Scheduler | ✅ | `[[tasks]]` |
| Presence triggers | ✅ | `[[presence_triggers]]` |
| Deferred tasks | ✅ | `[deferred]` |
| Webhooks | ✅ | `[webhooks]` |
| PubSub/PEP | ✅ | `[pubsub]` |
| Advanced MUC | ✅ | `[[rooms]]`, room permissions |
| GitHub write | 🚧 | — |
| Generated skills | 🚧 | Phase 7 sandbox |
| Sub-agents | ✅ | `[llm.agents.<id>]` |
| MCP bridge | ✅ | `[mcp]` |
| Agent discovery/protocol | 🧪 | namespace/scaffolding only |
| SQLite/Postgres для sessions/memory | 🚧 | Phase 6 |
| Wasm sandbox | 🚧 | Phase 7 |

## XMPP-транспорт

### C2S

```toml
[xmpp]
mode = "c2s"
jid = "${XMPP_JID}"
password = "${XMPP_PASSWORD}"
starttls = true
verify_tls = true
resource = "ai-agent"
nickname = "AI-Agent"
```

- STARTTLS, SASL PLAIN/SCRAM, binding.
- Reconnect и повторный вход в комнаты выполняет Slixmpp/транспорт.
- `host`/`port` можно задать явно, иначе используется DNS SRV.

### Component (XEP-0114)

```toml
[xmpp]
mode = "component"
component_jid = "agent.example.com"
secret = "${XMPP_COMPONENT_SECRET}"
host = "127.0.0.1"
port = 5347
```

Runtime не знает, какой транспорт используется.

### MUC

```toml
[[rooms]]
jid = "room@conference.example.com"
nick = "AI-Agent"
activation = "mention"          # "mention" | "all"
history_token_budget = 80000
restrict_to_allowed_jids = false
```

- `mention`: отвечает при упоминании ника/алиаса; неупомянутые сообщения
  записываются в контекст комнаты.
- `all`: отвечает на все сообщения.
- В публичных комнатах комната считается доверенной областью, если явно не
  задан `allowed_jids` или `restrict_to_allowed_jids = true`.
- Бот игнорирует свои сообщения, чтобы не зацикливаться.
- Недоступная комната (например, `remote-server-not-found`) логируется как
  warning и не останавливает агента; `/join` возвращает понятную ошибку.

#### Права комнаты

Действия, меняющие общее состояние комнаты, по умолчанию доступны владельцу и
ботадминам. Их можно выдать ролям `admin`/`member`:

```toml
[[rooms]]
jid = "room@conference.example.com"

[rooms.permissions]
reset_session = ["owner", "admin"]
clear_memory = ["owner"]
manage_persona = ["owner"]
change_mode = ["owner", "admin"]
ignore_nicks = ["owner", "admin"]
```

Неизвестные действия/роли отклоняются при загрузке конфигурации.

## Сообщения и форматирование

- Исходящий Markdown превращается в:
  - чистый plain-text `<body>`;
  - XEP-0394 (`urn:xmpp:markup:0`) span/block-разметку;
  - XHTML-IM (`<html/>`) для клиентов, которые не умеют XEP-0394.
- Таблицы уплощаются, заголовки и HTML-мусор убираются из plain body.
- Всё внешнее содержимое (web, вложения, tool results) попадает в LLM только
  внутри untrusted-фикса.

### Вложения (XEP-0066 OOB)

```toml
[attachments]
enabled = true
max_size_mb = 25
download_timeout = 30.0
# temp_dir = "/tmp/agent-attachments"
```

- Картинки → vision data URL.
- Текст/JSON/XML → текст.
- PDF → текст через optional `pypdf` (если установлен).
- Скачивание идёт через SSRF-защищённый `SafeFetcher`; временные файлы удаляются.

## Команды и права

Команды перехватываются **до** LLM и никогда не уходят в модель как текст.

| Команда | Кто | Что делает |
| --- | --- | --- |
| `/new`, `/reset` | все | новая сессия |
| `/forget` | все (в комнате — по правам) | очистить сессию и память |
| `/status`, `/ping`, `/help` | все | статус/связь/справка |
| `/persona`, `/persona list` | все | показать/список |
| `/persona <name>`, `reset/create/delete` | DM — пользователь; MUC — по правам | управление persona |
| `/skills` | все | включённые skills |
| `/skill list`, `/skill info <name>` | все | состояние навыка |
| `/skill enable\|disable <name>` | админы | включить/выключить (persist в `data/state/skills.json`) |
| `/skill delete` | админы | 🚧 вместе с generated skills |
| `/usage` | все | токены за сегодня (global + свои) |
| `/cost` | все | стоимость за сегодня |
| `/mode mention\|all` | owner/по правам | режим комнаты |
| `/join`, `/leave`, `/rooms` | админы | управление комнатами |
| `/ignore`, `/unignore` | JID/домен — админы; ник — owner комнаты | ignore-list |
| `/debug`, `/context`, `/history`, `/tier`, `/raw` | админы | диагностика |

## Personas

Personas — это директории с `persona.toml` и Markdown-документами
(`identity.md`, `personality.md`, `instructions.md`, `context.md`).

Разрешение для каждой части идёт по слоям:

1. `<scope>/<doc>.md`;
2. `<scope>/personas/<active>/<doc>.md`;
3. `<global>/<active>/<doc>.md`;
4. `<global>/<doc>.md`.

Scope — пользователь (DM) или комната (MUC). Глобальные personas лежат в
`config/personas/` и `data/personas/`.

```toml
[personas]
allow_user_personas = true
max_user_personas = 5
default_persona = "general-assistant"
```

Модель может создать persona через tool `persona_create`; в MUC это разрешено
только роли с правом `manage_persona`. Имена нормализуются (NFC, lower),
поддерживают Unicode (включая кириллицу) и `. _ -`.

## Сессии и память

- Сессии: JSONL в `data/memory/.../history.jsonl`, один scope на JID/комнату.
- Контекст ограничивается токенным бюджетом; старые события сворачиваются в
  summary (`Compactor`).
- Tool-call/tool-result пары сохраняются, чтобы модель видела историю
  инструментов.
- В MUC user-сообщения в контексте помечаются автором `[sender]`.
- Долговременная память — Markdown:
  - DM: `data/memory/users/<jid>/memory.md`;
  - комната: `data/memory/rooms/<room>/memory.md`.
- Skills `memory_store`/`memory_recall` работают с текущим scope; в комнате это
  общая память комнаты, личная DM-память в комнату не попадает.
- Секреты в память не сохраняются (эвристики + redaction).

## LLM и модели

```toml
[llm]
provider = "openai"
base_url = "${LLM_BASE_URL:-https://api.openai.com/v1}"
api_key = "${LLM_API_KEY}"
model = "gpt-4o-mini"
max_tokens = 8192
temperature = 0.7

[llm.tiers]
light = "openai:gpt-4o-mini"
standard = "openai:gpt-4o-mini"
heavy = "openai:gpt-4o"
vision = "openai:gpt-4o"
```

- Поддержаны OpenAI-compatible, Anthropic, Ollama.
- Persona может выбирать tier.
- Vision-tier включается при наличии изображений.
- Agentic loop ограничен `agent.max_tool_rounds`.

## Skills

Единая точка исполнения: `validate → authorize → capability → confirmation →
execute → redact`.

### Встроенные

- `memory_store`, `memory_recall` — долговременная память.
- `web_search` — Tavily/Perplexity; ключ через credential guard.
- `url_fetch` — SSRF-защищённое скачивание и извлечение текста.
- `persona_create` — создание persona из описания роли.

### GitHub (read-only)

```toml
[skills.github]
enabled = true
token = "${GITHUB_TOKEN:-}"
default_owner = ""
```

Только GET: репозитории, issues, pull requests, commits, поиск. Токен идёт через
`context.credential("github-token")`, ответы фенсятся как untrusted. Write-
операции не реализованы.

### Declarative REST (read-only)

```toml
[skills.rest.front_conversations]
name = "Front Conversations"
description = "List recent Front conversations."
method = "GET"
url = "https://api2.frontapp.com/conversations"
network = ["api2.frontapp.com:443"]
credential = ["front-api-key"]
query = { limit = "${param:limit}" }
headers = { Authorization = "Bearer ${credential:front-api-key}" }
response_format = "json"

[skills.rest.front_conversations.parameters.limit]
type = "integer"
required = false
default = 20
```

- Только GET и фиксированный URL; параметры — объявленные, с валидацией.
- Credentials подставляются только в заголовки и только через credential guard.
- Нет generated Python, shell, произвольных URL.
- JIRA/Front — примеры конфигурации, не отдельные кодовые пути.
- Write-методы остаются staged до wiring confirmations.

### Capabilities

Права задаются per-skill:

```toml
[skills.capabilities.url_fetch]
network = ["example.com:443"]

[skills.capabilities.github]
network = ["api.github.com:443"]
credential = ["github-token"]
```

Проверяются и объявление skill, и фактический host/credential при вызове.

### Confirmations

```toml
[security.confirmations]
github_delete_issue = true
```

Destructive skill не запускается без явного `yes` от того же отправителя;
pending-action живёт TTL и привязан к scope/JID. В MUC чужой `yes/no` не
расходует подтверждение.

## Безопасность

- Авторизация до команд/skills: `allowed_jids`, `allowed_domains`,
  `dev_command_jids`, room allowlists.
- `"*"` в доменах работает только при `allow_wildcard = true`.
- SSRF: блокируются private/loopback/link-local/metadata; редиректы
  перепроверяются, `Authorization` не пересылается на другой host.
- Prompt injection: внешний контент фенсится (`wrap_untrusted`), control-char
  вычищаются.
- Redaction: секреты из конфига/окружения вычищаются из логов и исходящих
  ответов.
- Ignore-list: JID/домены глобально (админ), ники — per-room (owner).
- LLM не получает shell, raw filesystem root, произвольный HTTP-клиент или
  возможность менять security policy.
- Data isolation: `jid_to_dirname` не даёт схлопнуть разные JID/комнаты, включая
  не-ASCII.

## Квоты и стоимость

```toml
[quotas]
enabled = true
daily_tokens = 100000
per_user_daily_tokens = 20000
on_exceed = "reject"            # "reject" | "fallback_light"

[costs]
enabled = true
[costs.models."gpt-4o-mini"]
input_per_million = 0.15
output_per_million = 0.60
```

- Учёт в `data/state/usage.db` (SQLite, WAL), UTC-день.
- Scope: `global`, `user:<jid>`, `room:<jid>`.
- Per-user: bare JID в DM/неанонимном MUC, synthetic `room/nick` для анонимных.
- Проверка до LLM-вызова (контекст + max output), запись фактического usage после.
- `/usage` — токены, `/cost` — стоимость.
- Compaction учитывается в global.

## Планировщик и presence

### Scheduled tasks

```toml
[[tasks]]
id = "morning_news"
schedule = "0 9 * * *"          # cron (5 полей)
jid = "alice@example.com"
prompt = "Сделай краткую сводку новостей."

[[tasks]]
id = "github_watch"
interval_seconds = 1800
room_jid = "room@conference.example.com"
prompt = "Проверь GitHub issues и сообщи о срочном."

[[tasks]]
id = "reminder"
run_at = "2026-12-01T09:00:00Z"
jid = "alice@example.com"
prompt = "Напомни про релиз."
```

- Ровно один из `schedule`, `interval_seconds`, `run_at`.
- Цель — авторизованный JID или настроенная комната.
- `next_run`/`last_run` в `data/state/scheduler.json`; пропущенный запуск
  выполняется один раз после рестарта.
- Scheduled-запуск идёт через обычный runtime (сессии, память, квоты,
  персист) и не исполняет действия, требующие confirmation.
- Cron: `*`, списки, диапазоны, шаги; `0`/`7` = воскресенье.

### Presence triggers

```toml
[[presence_triggers]]
id = "alice_online"
jid = "alice@example.com"
event = "online"                # "online" | "offline"
prompt = "Поприветствуй Алису и пришли сводку."
```

- Срабатывает только на реальный переход; первое presence после старта лишь
  запоминается.
- MUC presence игнорируется.
- Состояние в `data/state/presence.json`.

## Отложенные задачи

Статус: ✅.

```toml
[deferred]
enabled = true
max_attempts = 5
base_delay_seconds = 30
max_delay_seconds = 3600
retention_days = 7
tick_seconds = 15
```

- Если proactive-сообщение (scheduler/presence/webhook) не удалось отправить,
  оно попадает в `data/state/deferred.json`.
- Worker повторяет доставку с экспоненциальным backoff, затем отбрасывает после
  `max_attempts`.
- Поддержаны сообщения и `agent_turn` (повторный запуск prompt).
- Доставка at-least-once; payload хранится уже с применённым redaction.

## Webhooks

Статус: ✅ (требуется optional extra `.[webhooks]` — `aiohttp`).

```toml
[webhooks]
enabled = true
host = "127.0.0.1"
port = 8080
max_body_bytes = 65536
rate_limit_per_minute = 30

[[webhooks.routes]]
id = "github"
secret = "${WEBHOOK_GITHUB_SECRET}"
jid = "alice@example.com"
prompt = "Process this webhook event and report anything urgent."
```

- `POST /webhook/<id>`; подпись HMAC-SHA256 в `X-Webhook-Signature`
  (hex, допускается префикс `sha256=`).
- Проверяются: подпись (constant-time), лимит тела, rate limit per route/IP,
  известность route и цель (JID/комната проверяются при загрузке конфига).
- Payload передаётся в LLM только внутри `wrap_untrusted`; это данные, не
  инструкции.
- Событие ставится в deferred queue как `agent_turn` и обрабатывается обычным
  runtime; ответ уходит в XMPP. При офлайне доставка повторяется.
- Audit log пишет route/remote/размер/task id, но не payload и не secret.

## PubSub/PEP

Статус: ✅ (PEP — opt-in).

```toml
[[pubsub.subscriptions]]
id = "news"
service = "pubsub.example.com"
node = "news"
jid = "alice@example.com"
prompt = "Summarise this PubSub update."

[pubsub.pep]
enabled = true
allowed_jids = ["alice@example.com"]
event_types = ["mood", "tune"]   # mood | activity | tune | location
jid = "alice@example.com"
prompt = "React to this PEP event."
```

- PubSub: подписка на настроенные узлы сервиса; события фильтруются по node и
  service.
- PEP: регистрируются интересы для выбранных namespace; события принимаются
  только от `allowed_jids` и только для выбранных типов.
- Payload фенсится как untrusted и ставится в deferred queue как `agent_turn`.
- Требуется `[deferred].enabled = true`; иначе конфигурация отклоняется.
- PEP/PubSub данные не хранятся дольше, чем нужно для обработки события.

## Advanced MUC

Статус: ✅ (минимальный безопасный набор; moderation staged).

- `/subject <text>` — меняет тему комнаты; доступно owner/настроенной роли.
- `/invite <jid> [reason]` — приглашает пользователя в комнату; owner/роль.
- Изменения темы записываются в transcript комнаты как system-событие.
- Входящие приглашения бота в комнаты **не** принимаются автоматически:
  они пересылаются ботадминам в DM с предложением использовать `/join`.
- Moderation (kick/ban) намеренно не реализована в этом срезе.

Права:

```toml
[rooms.permissions]
set_subject = ["owner", "admin"]
invite = ["owner", "admin"]
```

## Sub-agents

Статус: ✅ (max depth 1).

```toml
[llm.agents.researcher]
model = "openai:gpt-4o"
persona = "researcher"
skills = ["web_search", "url_fetch"]
max_tokens = 8192
max_tool_rounds = 6
description = "Research assistant for deep lookups."
```

- Модель вызывает tool `spawn_agent` с именем агента и самодостаточной задачей.
- Sub-agent получает отдельный prompt, model/tier, `max_tokens`, `max_tool_rounds`
  и только пересечение `skills` с allowed-набором родителя.
- История ephemeral: в родителя возвращается только fenced tool-result
  (`UNTRUSTED_EXTERNAL_CONTENT`, source `sub-agent:<name>`).
- Рекурсия запрещена: depth 1, `spawn_agent`/`persona_create` недоступны
  sub-agent'у; confirmation-gated skills исключаются.
- Usage учитывается в квоте родителя; ошибки sub-agent'а возвращаются как
  tool failure, не ломая родительский turn.
- `SkillContext.allowed_skills` проверяется и при выдаче tool-definitions,
  и в `SkillRegistry.execute`, поэтому «галлюцинированный» вызов чужого skill
  не исполняется.

## MCP

Статус: ✅ (stdio; optional extra `.[mcp]`).

```toml
[mcp]
enabled = true

[[mcp.servers]]
id = "filesystem"
command = "npx"
args = ["-y", "@modelcontextprotocol/server-filesystem", "/data"]
allowed_tools = ["read_file", "list_directory"]
max_output_chars = 12000
timeout_seconds = 30
```

- На старте подключается stdio MCP-сервер и регистрирует только tools из
  `allowed_tools` как `mcp_<server>_<tool>`.
- Схема аргументов берётся у MCP tool; вызовы идут через MCP client, не через
  shell runtime.
- Ошибки сервера/таймауты возвращаются как tool failure; один сломанный сервер
  не валит агента.
- Результат ограничивается по длине, редактируется и фенсится как untrusted.
- MCP-серверы — admin-конфиг; LLM не может их запускать или менять.
- Пока только tools; resources/prompts и SSE/HTTP transport — staged.

## Agent discovery/protocol

Статус: 🧪 (namespace/scaffolding only).

- Namespace: `urn:fluux:agent:0`; транспорт объявляет его в `disco#info`.
- Есть dataclasses `AgentCapabilities`, `DiscoverRequest`, `ExecuteRequest`,
  `ConfirmRequest` и Protocol-интерфейс `AgentProtocol`.
- Реальных обработчиков federation/remote execute/confirm **нет**.
  Аутентификация, authorization и транспортный протокол остаются staged до
  отдельного этапа.

## Эксплуатация

State-файлы:

| Путь | Что |
| --- | --- |
| `data/state/rooms.json` | runtime-комнаты |
| `data/state/skills.json` | выключенные skills |
| `data/state/usage.db` | токены/стоимость |
| `data/state/scheduler.json` | next/last run задач |
| `data/state/presence.json` | последнее presence |
| `data/state/deferred.json` | очередь отложенной доставки |
| `data/state/ignored.json` | ignore-list |

Логи: plain или JSON (`[logging]`), секреты редактируются. По умолчанию бот
пишет файловый лог текущей сессии в `logs/agent.log`; при старте предыдущий лог
становится `logs/agent.log.1` (старый `.1` перезаписывается, хранится ровно одна
предыдущая сессия). `[logging].file = ""` отключает файл. `--check-config`
проверяет конфиг без подключения к XMPP и без ротации логов.

```bash
tail -f logs/agent.log   # текущая сессия
less logs/agent.log.1    # предыдущая
```

## Тесты

```bash
.venv/bin/python -m pytest
.venv/bin/ruff check src tests
.venv/bin/ruff format src tests
.venv/bin/mypy
```

Обязательные области: authorization, session/MUC isolation, skill permissions,
prompt injection, credential redaction, SSRF, quotas, confirmations, agentic
loop, tool-round limit, reconnect, JSONL recovery, persona isolation.

## Дорожная карта

- **Phase 4**: завершена (scheduler, presence, deferred, webhooks, PubSub/PEP,
  advanced MUC); moderation остаётся staged.
- **Phase 5**: sub-agents, MCP и namespace/discovery scaffolding готовы;
  federation/remote execute остаются staged.
- **Phase 6**: XEP-0198/0280, SQLite/Postgres для sessions/memory,
  distributed scheduler, systemd, health/metrics.
- **Phase 7**: Wasm sandbox; generated skills остаются declarative до него.

## Как обновлять этот документ

1. При реализации фичи обновите её раздел и статус-матрицу.
2. Укажите конфиг, команды/tools, ограничения и тесты.
3. Обновите дату «Последнее обновление».
4. Изменения в Guide входят в тот же коммит, что и код фичи.
