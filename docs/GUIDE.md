# AIXmppBot — подробное руководство

Этот документ — live-руководство по реализованным возможностям проекта. Он
обновляется в том же коммите, что и соответствующая функция.

Статусы:

- ✅ — реализовано и покрыто тестами;
- 🚧 — запланировано/начато, но ещё не работает;
- 🧪 — экспериментально, может измениться.

> Последнее обновление: 2026-11-28.

## Содержание

1. [Быстрый старт](#быстрый-старт)
2. [Конфигурация: основы](#конфигурация-основы)
3. [Архитектура](#архитектура)
4. [Матрица возможностей](#матрица-возможностей)
5. [XMPP-транспорт](#xmpp-транспорт)
6. [Сообщения и форматирование](#сообщения-и-форматирование)
7. [Команды и права](#команды-и-права)
8. [Personas](#personas)
9. [Сессии и память](#сессии-и-память)
10. [Хранение данных и миграция](#хранение-данных-и-миграция)
11. [LLM, tiers и провайдеры](#llm-tiers-и-провайдеры)
12. [Skills](#skills)
13. [Безопасность](#безопасность)
14. [Квоты и стоимость](#квоты-и-стоимость)
15. [Планировщик и presence](#планировщик-и-presence)
16. [Отложенные задачи](#отложенные-задачи)
17. [Webhooks](#webhooks)
18. [PubSub/PEP](#pubsubpep)
19. [Advanced MUC](#advanced-muc)
20. [Справочник параметров](#справочник-параметров)
21. [Диагностика ошибок](#диагностика-ошибок)
22. [Эксплуатация](#эксплуатация)
23. [Тесты](#тесты)
24. [Дорожная карта](#дорожная-карта)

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

Опциональные extras: `.[ollama]`, `.[mcp]`, `.[rag]`, `.[vision]`,
`.[render]`, `.[webhooks]`. Для `[render]` также нужны системный пакет
Graphviz (`apt install graphviz`, команда `dot`) и для schemdraw —
`bubblewrap` (`bwrap`), `prlimit`, `timeout`, включённые unprivileged user
namespaces и системный `python3`, которому доступны `schemdraw[matplotlib]`.

## Конфигурация: основы

Конфиг — TOML-файл; пример лежит в `config/agent.toml.example`, рабочий файл —
`config/agent.toml` (он в `.gitignore`). Секреты лучше держать в `.env`, а не в
самом TOML.

### Источники и приоритет

1. Переменные окружения процесса.
2. `.env` рядом с конфигом.
3. `.env` в текущем рабочем каталоге.
4. Литеральные значения в TOML.

`${VAR}` подставляет env-переменную; `${VAR:-default}` — переменную или default.
Если переменная не задана и default нет, загрузка конфига падает с `ConfigError`.
Секреты, попавшие в конфиг, регистрируются в redactor и вычищаются из логов,
истории и tool-результатов.

### Списки

Поля-списки (`allowed_jids`, `allowed_domains`, `dev_command_jids`, ...)
принимают TOML-массив или comma-separated строку:

```toml
allowed_domains = ["example.com", "example.org"]
# или
allowed_domains = "${ALLOWED_DOMAINS:-example.com}"
```

### Проверка

```bash
./run.sh --check-config
```

Проверяются TOML, env-expansion, cross-field правила, cron, REST-определения,
room permissions, webhooks/PubSub/MCP-конфиги. `--check-config` не подключается
к XMPP и не ротирует лог-файлы.

### Статусы в справочнике

- ✅ — параметр работает;
- 🚧 — параметр объявлен, но пока не подключён/зарезервирован;
- 🧪 — экспериментально.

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
   ├─ memory/    sessions, structured memory, compaction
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
| DM + MUC (ignore/address/mention/all) | ✅ | `[xmpp]`, `[[rooms]]` |
| Chat states XEP-0085 | ✅ | автоматически |
| Markup XEP-0394 + XHTML-IM | ✅ | автоматически |
| OOB-вложения | ✅ | `[attachments]` |
| Авторизация JID/домен/комната | ✅ | `[security]`, `[[rooms]]` |
| Команды до LLM | ✅ | — |
| Personas (DM и комнаты) | ✅ | `[personas]`, `data/personas` |
| Sessions + компакция | ✅ | `[storage]`, `[llm]` бюджеты |
| Structured memory | ✅ | `[storage]`, `[memory]` |
| SQLite storage + migration | ✅ | `[storage]` |
| MariaDB backend | 🚧 | future |
| Memory FTS/embeddings | 🚧 | future |
| OpenAI/Anthropic/Ollama | ✅ | `[llm]` |
| Tiers / vision-ввод изображений | ✅ | `[llm.tiers]`, `[attachments]`, extra `[vision]` |
| web_search, url_fetch | ✅ | `[skills.web_search]` |
| HTTP Upload (`upload_text_file`, XEP-0363) | ✅ | `[skills.http_upload]` |
| Рендер схем/диаграмм PNG (`render_schematic`, `render_diagram`) | ✅ | `[skills.render]`, extra `[render]`, `dot` |
| GitHub read-only | ✅ | `[skills.github]` |
| TTRSS | ✅ | `[skills.ttrss]` |
| Nextcloud CardDAV/CalDAV (`VEVENT`, `VTODO`, RRULE) | ✅ | `[skills.nextcloud]` |
| Email (IMAP/POP3/SMTP, watches, digests, reply tracking) | ✅ | `[skills.email]` |
| MAM archive sync, local archive and `history_recall` | ✅ | `[mam]` |
| Declarative REST (GET) | ✅ | `[skills.rest.<id>]` |
| Capabilities + confirmations | ✅ | `[skills.capabilities.*]`, `[security.confirmations]` |
| Prompt-injection hardening | ✅ | — |
| SSRF-защита | ✅ | — |
| Redaction секретов | ✅ | `.env` / config |
| Квоты токенов | ✅ | `[quotas]` |
| Учёт стоимости | ✅ | `[costs]` |
| Scheduler | ✅ | `[[tasks]]` |
| Dynamic tasks (`schedule_task`) | ✅ | `/tasks`, `/task delete` |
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
- `resource`: если в `jid` нет `/resource`, берётся `xmpp.resource`; если JID
  уже содержит ресурс, он имеет приоритет. Пустой `resource` — сервер сгенерирует
  ресурс сам. В component-режиме `resource` не применяется.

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
activation = "address"          # ignore | address | mention | all
history_token_budget = 80000
restrict_to_allowed_jids = false
min_affiliation = "member"      # none | member | admin | owner
```

- `address` (default): отвечает, только если сообщение начинается с ника/алиаса
  и `:` или `,` — например `Бот, как дела?` или `Бот: как дела?`. `@Бот` и ник
  внутри предложения не считаются обращением.
- `mention`: отвечает, если ник/алиас встречается в тексте где угодно.
- `all`: отвечает на все сообщения.
- `ignore`: не отвечает на обычные сообщения, но пишет их в контекст комнаты;
  slash-команды продолжают работать, чтобы можно было вернуть режим.
- Режим меняется в рантайме: `/mode <mode>` (алиас `/set activation <mode>`).
- Доступ в комнату проверяется в таком порядке: бот-админ → ignore JID/ника →
  `outcast` → `allowed_jids` → `restrict_to_allowed_jids` → `min_affiliation`.
- Бот-админ (`security.dev_command_jids`) обходит room-ограничения, включая
  ignore и `outcast`; это логируется. Confirmation, capabilities, SSRF и
  redaction для него продолжают действовать.
- По умолчанию `min_affiliation = "member"`: работают `member`, `admin`,
  `owner`, а гости (`none`) — нет. `"none"` разрешает всех occupant’ов
  (прежнее поведение), `"admin"`/`"owner"` ужесточают доступ.
- `allowed_jids` (непустой) остаётся авторитетным списком реальных JID и
  перекрывает affiliation-порог; анонимные occupant’ы в этом режиме denied.
- `restrict_to_allowed_jids = true` применяет глобальный allowlist к реальному
  JID; анонимные denied.
- `affiliation` виден и в анонимных комнатах, поэтому `member+` там работает;
  бот-админа в анонимной комнате по JID распознать нельзя.
- Изменяемые в рантайме настройки комнаты: `/settings` и
  `/set <key> <value>`. Сейчас это `activation` и `min_affiliation`;
  сохраняются только эти overrides в `data/state/room_settings.json`.
- Бот игнорирует свои сообщения, чтобы не зацикливаться.
- При входе в комнату история не запрашивается (`history maxchars="0"`);
  сообщения с XEP-0203 `<delay/>` (реплей истории/offline) игнорируются, чтобы
  бот не отвечал на старые сообщения после перезапуска.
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
max_image_size_mb = 10
max_images_per_message = 4
image_timeout = 15.0
image_max_redirects = 3
image_max_dimension = 1568
allow_private = false
# temp_dir = "/tmp/agent-attachments"
```

- Картинки (PNG/JPEG/GIF/WebP/BMP/TIFF по magic bytes) → временный vision
  data URL только в памяти. Изображения не кэшируются на диске и не пишутся
  в сессию, MAM/архив, логи или память. EXIF/ICC/комментарии удаляются,
  поворот по EXIF применяется, большая сторона уменьшается до
  `image_max_dimension`.
- Требуется optional extra: `pip install -e ".[vision]"` (Pillow). Без него
  агент возвращает локализованную ошибку, а не падает.
- Изображения принимаются только при **строгом** vision-тире: активная
  persona должна иметь `tier = "vision"`, а `[llm.tiers].vision` быть задан.
  Автопереключения нет; иначе локальная ошибка без вызова LLM.
- `max_images_per_message` ограничивает число изображений за сообщение/ход
  (лишние пропускаются со счётчиком); `url_fetch` добавляет изображения в
  тот же transient-контекст следующего LLM-вызова и не сохраняет их в
  транскрипт.
- Текст/JSON/XML → текст.
- PDF → текст через optional `pypdf` (если установлен).
- Скачивание идёт через SSRF-защищённый `SafeFetcher`;
  `allow_private` по умолчанию `false`, для `url_fetch` можно переопределить
  в `[skills.url_fetch]`. Временные файлы (только для текста/PDF) удаляются.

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
| `/mode <mode>` | owner/по правам | режим комнаты: `ignore`, `address`, `mention`, `all` |
| `/settings` | owner/по правам | показать изменяемые настройки комнаты |
| `/set <key> <value>` | owner/по правам | изменить настройку комнаты |
| `/triggers` | owner/admin | список room-presence триггеров |
| `/trigger delete <id>` | owner/admin | удалить динамический триггер |
| `/lastseen <ник\|jid>` | любой участник, допущенный в комнату | когда участник последний раз был в комнате |
| `/permissions` | все | показать роли прав комнаты |
| `/permission set\|reset <action> [roles]` | owner | изменить роли прав |
| `/join`, `/leave`, `/rooms` | админы | управление комнатами |
| `/ignore`, `/unignore` | JID/домен — админы; ник — owner комнаты | ignore-list |
| `/debug`, `/context`, `/history`, `/tier`, `/raw` | админы | диагностика |

Неизвестные slash-сообщения (например `/me` или опечатка `/hlep`) молча
игнорируются: ответа нет, в LLM они не передаются и chat state не меняют.

`/raw` доступна только dev-JID при `security.allow_raw_xml = true`. Она
показывает последнюю входящую сырую XMPP-станзу текущего диалога (DM, общая
комната или PM `room/nick`), обрезанную до 4000 символов и очищенную
`Redactor`; сама команда `/raw` снимок не перезаписывает. В историю/LLM ответ
не попадает.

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

Встроенная `general-assistant` разрешает `web_search`, `url_fetch`,
`memory_store`, `memory_recall` и `schedule_task`. Если у persona задан явный
список `skills`, инструменты вне него модели не показываются.

Модель может создать persona через tool `persona_create`; в MUC это разрешено
только роли с правом `manage_persona`. Имена нормализуются (NFC, lower),
поддерживают Unicode (включая кириллицу) и `. _ -`.

`[persona.defaults].max_tokens_per_message` задаёт лимит вывода для персоны
(256–32768); поверх него всегда действует глобальный `[llm].max_tokens`.
`persona.toml` `name`/`description` отображаются в `/persona list`.

## Сессии и память

- Сессии привязаны к scope (`users/<jid>` или `rooms/<room>`) и сохраняются
  через выбранный backend: JSONL (`filesystem`) или `session_events` в SQLite.
- Контекст ограничивается токенным бюджетом; старые события сворачиваются в
  summary (`Compactor`).
- Tool-call/tool-result пары сохраняются, чтобы модель видела историю
  инструментов.
- В MUC user-сообщения в контексте помечаются автором `[sender]`.
- Долговременная память — структурированные записи (`memory_entries`):
  `content`, `category`, `source`, `created_at`, `updated_at`, `pinned`.
- В system prompt попадают только `pinned + последние prompt_entries` записей,
  а не весь объём памяти.
- `memory_store` добавляет запись в текущий scope; `memory_recall` возвращает
  recent/search с лимитом. В комнате это общая память комнаты, личная DM-память
  в комнату не попадает.
- Markdown (`memory.md`) — экспорт для человека, а не источник истины в SQLite.
- Секреты в память не сохраняются (эвристики + redaction).

## MAM-архив и восстановление памяти

```toml
[mam]
enabled = false
dm = true
fulltext_search = true
debug = false
backfill_days = 365
backfill_max_messages = 2000
sync_on_activity = true
sync_interval_seconds = 300
initial_days = 30
page_size = 50
max_messages_per_sync = 500
request_timeout = 20.0
bootstrap_context_messages = 30
max_message_chars = 12000
rooms = []                 # явный allowlist комнат (включая публичные opt-in)
```

- Архив хранит сообщения отдельно от активной сессии, поэтому `/new`,
  compaction и перезапуск не стирают историю. В SQLite это таблица
  `archive_messages` (`SCHEMA_VERSION = 6`), в файловом backend —
  `data/memory/<scope>/archive.jsonl`.
- Scope-изоляция: личные DM — `users/<jid>`, комнаты — `rooms/<room>`,
  MUC PM — `rooms/<room>/pm/<identity>`. Поиск никогда не смешивает scope.
- XEP-0313 (`xep_0313`): в C2S личный MAM запрашивается с фильтром `with`
  для DM; для комнат из `[mam] rooms` запрашивается MAM комнаты. В component
  mode личный DM-архив недоступен (возвращается fail-soft `unsupported`);
  MUC MAM пробуется, если сервер его поддерживает. MUC PM синхронизируется
  только через live-архив, если сервер не умеет надёжно сопоставлять PM.
- Синхронизация выполняется при активности scope (ограниченно, с таймаутом),
  периодически/после reconnect для известных scope и вручную через
  `history_recall(sync=true)`. Ошибки MAM, timeout, `feature-not-implemented`
  и отсутствие поддержки не ломают чат. Курсор хранит timestamp/archive_id,
  использует окно перекрытия и дедупликацию; `has_more` продолжает backfill
  на следующем проходе. Архив хранит исходный текст сообщений (без маскирования
  секретов, как и активная сессия), но не сырой XML и не бинарные вложения;
  `Redactor`/`looks_like_secret` применяются только к debug-логам и служебным
  ошибкам.
- `history_recall` ищет по локальному архиву текущего scope: `query`,
  `from`/`to`, `sender`, `limit`, `order` (`asc`/`desc`), `sync`,
  `backfill`. `order=asc` выбирает самые ранние совпадения, `order=desc` —
  самые поздние; сортировка выполняется по нормализованному UTC timestamp
  (`YYYY-MM-DDTHH:MM:SS.ffffffZ`). В каждом ответе (включая пустой)
  возвращаются `coverage` (`from`/`to`/`count`), `order`, `has_more`, `status`
  и локализованная строка «Просмотрено: ...»; результаты fenced untrusted.
  `backfill=true` запускает обратную пагинацию MAM (до `backfill_days`,
  пустой страницы, `has_more=false`, лимита или таймаута) и не сдвигает
  forward-курсор.
- Дедупликация архива: Markdown live-ответа нормализуется до plain-текста
  (как в XMPP body), пробелы схлопываются; MAM-копия сопоставляется с live по
  `(bare sender, role, normalized body, |Δt| ≤ 5 с)`. При совпадении
  обновляется существующая строка (проставляются MAM `archive_id`/`message_id`/
  `stanza_id`), при этом сохраняются более информативное live-тело в Markdown
  и исходный timestamp; если MAM-копия пришла раньше, live-дубль не
  вставляется. Вставка/слияние идемпотентны (`INSERT ... ON CONFLICT DO
  NOTHING`/учёт занятого `dedupe_key` перед merge), поэтому повторный
  `mam_search` или sync не падает на UNIQUE-констрейнте. Разовая очистка старых дублей:
  `python -m agent --config ... --dedupe-archive` (сначала `--dry-run` — печатает
  пары без изменений); удаление записей, добавленных ошибочным серверным
  поиском (id из `cached_ids`): `--delete-archive-ids ID... --jid <jid>` или
  `--room <room>`.
- Единый формат timestamp во всех ответах — ISO 8601 UTC с микросекундами и
  `Z` (`YYYY-MM-DDTHH:MM:SS.ffffffZ`); `source` всегда заполнен (`live`/`mam`).
  `dropped_by_dates` — число сообщений, которые сервер вернул вне заданных
  границ и которые отбросила защитная клиентская пост-фильтрация; при
  корректном сервере оно равно `0`.
- `[mam] debug = true` включает DEBUG-лог MAM-обмена: `queryid`, `with`,
  `start`, `end`, `max`, режим, длительность, размер/число результатов и
  идентификаторы/обрезанные тела результатов (≤200 символов, после
  `Redactor`); пароли и Authorization в лог не попадают.
- Bootstrap: при пустой локальной сессии (новый data dir/data loss) последние
  `bootstrap_context_messages` сообщений MAM подставляются в контекст как
  исторические данные, а не новые инструкции. `/new` подавляет
  автоподмешивание (`bootstrap_suppressed`), но архив остаётся доступен через
  `history_recall`.
- `/forget` очищает сессию, долговременную память, **локальный MAM-архив** и
  сдвигает курсор, чтобы старые сообщения не импортировались заново.
  Серверный архив при этом не удаляется.
- MAM-сообщения никогда не реплеятся как новые входящие и не вызывают
  автоответов; live-сообщения и ответы агента тоже записываются в архив и
  дедуплицируются с MAM.
- XEP-0431 Full Text Search in MAM (experimental/Deferred): отдельный tool
  `mam_search` с `query`, `from`/`to`, `limit`, `order`. Перед запросом
  проверяется feature `urn:xmpp:fulltext:0` (и `urn:xmpp:mam:2`) через Service
  Discovery; запрос уходит в MAM-форму с полем `{urn:xmpp:fulltext:0}fulltext`
  (FORM_TYPE `urn:xmpp:mam:2`) и RSM `max`. Ответ структурирован:
  `status` = `ok`/`no_hits`/`fallback_local`/`error`, `reason`, `search_mode`,
  `coverage`, `order`, `has_more`, `dropped_by_dates`, `partial_match`,
  `cached_added`, `matched_ids`, `cached_ids`, `already_cached_ids`, `messages`.
  `cached_ids` содержит только реально добавленные записи (равно
  `cached_added`), `already_cached_ids` — уже существовавшие/слитые, а
  `matched_ids` — все full-token совпадения. При `unsupported`/`timeout`/ошибке
  сервера выполняется локальный fallback `fallback_local` с покрытием
  локального индекса; `history_recall` остаётся чисто локальным. Серверные
  результаты дополнительно фильтруются по датам на клиенте (с
  `dropped_by_dates`), сортируются по timestamp и ограничиваются `limit`;
  порядок сервера не используется. Серверный XEP-0431-матчинг может быть
  нестрогим: если не все токены запроса присутствуют в сообщении, ответ
  помечается `partial_match=true` и такие сообщения **не кешируются**
  (`cached_added=0`); кешируются только сообщения с совпадением всех токенов
  (`cached_ids`). Найденные сообщения получают `source=mam` и не сдвигают
  sync-курсор `last_timestamp`/`last_sync_at`. `mam_search` работает только в
  текущем DM или комнате из `[mam] rooms`; MUC PM и component personal archive
  не поддерживаются. Локальный поиск — регистронезависимая подстрока по
  `sender`/`body`.

## Хранение данных и миграция

```toml
[storage]
backend = "sqlite"          # filesystem | sqlite
data_dir = "data"
database = "state/agent.db"  # относительно data_dir

[memory]
prompt_entries = 50
recall_limit = 200
```

`filesystem` остаётся fallback для обратной совместимости. `sqlite` — рекомендуемый
режим для новых установок.

### Что где хранится

| Хранилище | Данные |
| --- | --- |
| `data/state/agent.db` | `session_events`, `memory_entries`, `archive_messages`, `usage`, `scheduler_tasks`, `scheduled_task_defs`, `deferred_tasks`, `schema_migrations` |
| `data/personas/`, user/room personas | файлы (persona.toml + Markdown) |
| `data/state/rooms.json` | runtime-комнаты |
| `data/state/room_settings.json` | runtime-настройки комнат (override только whitelisted-полей) |
| `data/state/room_presence.json` | occupancy комнат для missed-reminder и триггеров |
| `data/state/room_presence_triggers.json` | динамические room-presence триггеры |
| `data/state/room_trigger_state.json` | состояние срабатывания room-триггеров |
| `data/state/room_permissions.json` | runtime-overrides прав комнат |
| `data/state/ttrss_accounts.json` | TTRSS-подключения (0600, секреты) |
| `data/state/ttrss_watches.json` | TTRSS watches/состояние polling |
| `data/state/nextcloud_accounts.json` | Nextcloud-подключения (0600, секреты) |
| `data/state/nextcloud_reminder_state.json` | Nextcloud reminder dedupe/state и target доставки |
| `data/state/nextcloud_access.json` | уровни доступа Nextcloud, Hats-правила и публичный флаг комнат |
| `data/state/email_accounts.json` | почтовые аккаунты и app passwords (0600) |
| `data/state/email_access.json` | уровни доступа почты, Hats-правила и публичный флаг комнат |
| `data/state/email_watches.json` | наблюдения за новыми письмами и их курсоры |
| `data/state/email_tracking.json` | отслеживание ответов на отправленные письма |
| `data/state/mam_state.json` | курсоры MAM, bootstrap и ошибки синхронизации |
| `data/memory/<scope>/archive.jsonl` | локальный архив переписки (`filesystem` backend) |
| `data/state/missed_reminders.json` | очередь missed-уведомлений |
| `data/state/skills.json` | выключенные skills |
| `data/state/ignored.json` | ignore-list |
| `data/state/presence.json` | последнее presence |
| `logs/agent.log`, `.1` | лог текущей/предыдущей сессии |

`rooms/skills/ignored/presence` остаются JSON: они маленькие и конфигоподобные.
Сессии, память, usage, scheduler и deferred переносятся в SQLite.

### Миграция

```bash
# остановите бота
python -m agent --migrate-storage
```

- создаёт backup каталога `data/` рядом с исходным;
- импортирует JSONL-сессии, `memory.md`, `usage.db`, `scheduler.json`,
  `deferred.json`;
- идемпотентен: повторный запуск не дублирует записи;
- исходные файлы не удаляет;
- после проверки выставьте `[storage] backend = "sqlite"`.

Старый `usage.db` остаётся для filesystem-режима; в SQLite-режиме usage живёт в
`agent.db`.

### MariaDB на будущее

- SQL-схема использует TEXT UUID, ISO-время и TEXT JSON без SQLite-only
  `AUTOINCREMENT`;
- версии схемы — в `schema_migrations` (текущая v5: `scheduled_task_defs.owner_key`);
- репозитории за Protocols (`SessionStore`, `MemoryStore`, state stores);
- поиск памяти будет за интерфейсом (SQLite FTS/LIKE сегодня, MariaDB FULLTEXT
  позже);
- PostgreSQL не планируется.

## LLM, tiers и провайдеры

```toml
[llm]
provider = "openai"          # openai | anthropic | ollama
base_url = "${LLM_BASE_URL:-https://api.openai.com/v1}"
api_key = "${LLM_API_KEY}"   # для Ollama можно оставить пустым
model = "gpt-4o-mini"

max_tokens = 8192
temperature = 0.7
request_timeout = 120.0

dm_history_token_budget = 50000
muc_history_token_budget = 80000

[llm.tiers]
light = "openai:gpt-4o-mini"
standard = "openai:gpt-4o-mini"
heavy = "openai:gpt-4o"
vision = "openai:gpt-4o"
```

### Что такое tier

`tier` — это **именованный профиль модели**, а не отдельный сервис и не
обязательно другая модель. На старте/во время turn'а runtime решает, какой
tier нужен, и router превращает его в пару `(провайдер, модель)`.

Поддержаны четыре tier:

| Tier | Когда используется |
| --- | --- |
| `light` | compaction контекста; quota fallback `fallback_light` |
| `standard` | обычный диалог, если persona не выбрала другой tier |
| `heavy` | persona, которой явно назначен `tier = "heavy"` |
| `vision` | только persona с явным `tier = "vision"` (и заданным `llm.tiers.vision`); изображения при другом tier отклоняются |

Автоматической классификации задач («перевод → light», «сложный research →
heavy») нет: tier выбирается persona/подсистемой/конфигом.

### Откуда берётся модель

| Ситуация | Порядок выбора |
| --- | --- |
| Обычный DM/MUC | persona.tier → `standard` → `llm.model` |
| Persona без tier | `standard` → `llm.model` |
| Компакция | `light` → `llm.model` |
| Картинки/vision-ввод | только persona.tier = `vision` и настроенный `llm.tiers.vision`; иначе локальная ошибка |
| Sub-agent | `[llm.agents.<id>].model` → persona.tier → `standard` → `llm.model` |
| Quota `fallback_light` | `light`; если tier не задан, quota отклоняет запрос |

Важно: **даже без persona обычный turn использует `standard`**. Если `standard`
пуст, происходит fallback на `llm.model`.

### Как парсится строка `provider:model`

- `openai:gpt-4o-mini` → провайдер `openai`, модель `gpt-4o-mini`.
- `ollama:qwen3` → провайдер `ollama`, модель `qwen3`.
- `ollama:deepseek-v4.1-flash:cloud` → провайдер `ollama`, модель
  `deepseek-v4.1-flash:cloud` (делим по первому `:`).
- Строка без известного префикса (`qwen3`, `gpt-4o`) → модель для
  `[llm].provider`.
- Неизвестный префикс не переключает провайдера: вся строка становится моделью
  основного провайдера.

### Провайдеры и ключи

| Провайдер | base_url по умолчанию | API key |
| --- | --- | --- |
| `openai` | `https://api.openai.com/v1` | `llm.api_key` для основного; иначе `OPENAI_API_KEY` |
| `anthropic` | `https://api.anthropic.com` | `llm.api_key` для основного; иначе `ANTHROPIC_API_KEY` |
| `ollama` | `http://127.0.0.1:11434` | не нужен |

`[llm].base_url` и `[llm].api_key` применяются **только к основному
провайдеру** (`llm.provider`). Если tier указывает на другого провайдера, для
него используются default base_url и его env-key.

Именно поэтому конфиг:

```toml
[llm]
provider = "ollama"
base_url = "http://microllama:11434"
api_key = ""
model = "deepseek-v4.1-flash:cloud"

[llm.tiers]
standard = "openai:gpt-4o-mini"
```

отправляет обычный запрос в `api.openai.com`, а не в Ollama. В логе это видно
как `POST https://api.openai.com/...` и, при пустом ключе, `401 Unauthorized`.
Ollama-клиент ключ не требует; запрос до него просто не доходит.

### Примеры

OpenAI:

```toml
[llm]
provider = "openai"
api_key = "${LLM_API_KEY}"
model = "gpt-4o-mini"

[llm.tiers]
light = "openai:gpt-4o-mini"
standard = "openai:gpt-4o-mini"
heavy = "openai:gpt-4o"
vision = "openai:gpt-4o"
```

Ollama (локальный или cloud-тег):

```toml
[llm]
provider = "ollama"
base_url = "http://127.0.0.1:11434"
api_key = ""
model = "qwen3"

# При смене провайдера tiers нужно убрать или переписать под Ollama:
[llm.tiers]
light = "ollama:qwen3"
standard = "ollama:qwen3"
heavy = "ollama:qwen3"
# vision = ""  # оставить пустым, если vision-модели нет
```

Ollama cloud-модель:

```toml
[llm]
provider = "ollama"
base_url = "http://microllama:11434"
model = "deepseek-v4.1-flash:cloud"

[llm.tiers]
standard = "ollama:deepseek-v4.1-flash:cloud"
light = "ollama:deepseek-v4.1-flash:cloud"
```

Anthropic:

```toml
[llm]
provider = "anthropic"
api_key = "${ANTHROPIC_API_KEY}"
model = "claude-3-5-sonnet-latest"

[llm.tiers]
standard = "anthropic:claude-3-5-sonnet-latest"
light = "anthropic:claude-3-5-haiku-latest"
```

Смешанный вариант (основной Ollama, тяжёлые задачи — OpenAI):

```toml
[llm]
provider = "ollama"
base_url = "http://127.0.0.1:11434"
model = "qwen3"

[llm.tiers]
standard = "ollama:qwen3"
heavy = "openai:gpt-4o"   # нужен OPENAI_API_KEY
```

### Остальные параметры `[llm]`

- `model` — модель по умолчанию; используется, если tier пуст.
- `max_tokens` — лимит выходных токенов на один вызов; также участвует в оценке
  квоты перед вызовом.
- `temperature` — температура генерации.
- `request_timeout` — таймаут HTTP-запроса к провайдеру.
- `dm_history_token_budget` / `muc_history_token_budget` — бюджет контекста для
  сборки истории (не лимит ответа модели).
- `system_prompt` — дополнительный текст к базовому system prompt.
- `[llm.agents.<id>]` — sub-agents: `model`, `persona`, `skills`,
  `max_tokens`, `max_tool_rounds`, `description`. `description` выводится в
  описании параметра `agent` инструмента `spawn_agent` (обрезка до 300
  символов на агента).

### Диагностика

- Смотрите `logs/agent.log`: там видно фактический URL провайдера
  (`api.openai.com`, `api.anthropic.com`, `.../api/chat` для Ollama).
- `PROVIDER 401` при `provider = "ollama"` почти всегда означает, что tier
  указывает на OpenAI/Anthropic.
- `--check-config` проверяет структуру, но не показывает эффективный tier;
  сверяйте `[llm.tiers]` вручную.
- Пустой `llm.tiers.vision` — изображения отклоняются локализованной ошибкой;
  автоматического fallback на standard нет. Для vision-ввода назначьте
  persona `tier = "vision"` и установите optional extra `.[vision]`.

## Skills

Единая точка исполнения: `validate → authorize → capability → confirmation →
execute → redact`.

### Встроенные

- `memory_store`, `memory_recall` — долговременная память.
- `web_search` — Tavily/Perplexity; ключ через credential guard.
- `url_fetch` — SSRF-защищённое скачивание и извлечение текста; изображения
  по magic bytes передаются как transient vision data URL (см. `[attachments]`).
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
- `allowed_jids` и `allowed_domains` объединяются по **OR**. `"*"` означает
  «любой домен», а не «только перечисленные JID»; он работает только при
  `allow_wildcard = true`.
- `subscription_policy`:
  - `approve_allowed` — подтверждать allowlisted JID, остальных отклонять;
  - `ignore` — не отвечать на запросы подписки;
  - `reject_all` — отклонять всех.
- `request_presence_subscription = true` — после входящего `subscribe` и
  approve отправить встречный `subscribe`, чтобы бот получал presence контакта.
  Контакт должен подтвердить встречный запрос; проактивно бот его не отправляет.
  Без двусторонней подписки DM `presence_triggers` не сработают.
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

- Учёт в `data/state/agent.db` при `backend="sqlite"` или `data/state/usage.db`
  для filesystem-режима (SQLite, WAL), UTC-день.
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
notify_if_away = true
```

Для config-задачи в комнате получатель задаётся явно:
`room_jid`, `notify_if_away = true`, `notify_jid`, опционально `notify_nick`.

- Ровно один из `schedule`, `interval_seconds`, `run_at`.
- Цель — авторизованный JID или настроенная комната.
- `next_run`/`last_run` в `data/state/scheduler.json`; пропущенный запуск
  выполняется один раз после рестарта. При `[storage] backend = "sqlite"` —
  в `agent.db`.
- Scheduled-запуск идёт через обычный runtime (сессии, память, квоты,
  персист) и не исполняет действия, требующие confirmation.
- Cron: `*`, списки, диапазоны, шаги; `0`/`7` = воскресенье.
- `[agent].timezone` задаёт IANA-зону для prompt и cron/naive `run_at`;
  `[[tasks]].timezone` переопределяет её для конкретной задачи.
- `notify_if_away = true` включает missed-reminder: если получатель отсутствовал,
  уведомление будет доставлено при следующем появлении **в том же канале**
  (DM → DM, комната → комната с упоминанием ника).
- Для config-задачи в комнате нужен `notify_jid`; `notify_nick` задаёт ник для
  упоминания. Без известного ника уведомление всё равно отправляется без него.

#### Задачи из чата (`schedule_task`)

Модель может создавать, перечислять и удалять задачи через tool
`schedule_task`; вручную доступны `/tasks` и `/task delete <id>`.

- Аргументы: `action`, `prompt`, `at` (ISO 8601), `delay_seconds`, `schedule`
  (cron), `interval_seconds`, `timezone`, `task_id`, `notify_if_away`,
  `visibility` (`private`/`room` только в PM).
- `action=update` меняет `notify_if_away` у задачи; только создатель.
- Удалить задачу может создатель или модератор комнаты (`owner`/`admin` либо
  ботадмин) при наличии права `schedule_tasks`. `member` с выданным правом
  может удалять только свои задачи. Владелец хранится как стабильный
  `owner_key` (`jid:…` / `occ:…`); legacy-задачи с синтетическим
  `room/nick` без стабильного ключа может удалить только модератор.
- Ровно один из `at` / `delay_seconds` / `schedule` / `interval_seconds`.
- Лимиты: 20 задач на scope, `interval_seconds >= 60`, prompt <= 1000 символов.
- Recurring-задачи создаются сразу, без confirmation; одноразовые — тоже.
- Задача доставляется только в текущий DM (владелец — JID) или текущую
  комнату; произвольную цель указать нельзя.
- В комнате создание/просмотр/удаление требует `schedule_tasks`; по умолчанию
  это owner и MUC admin, ботадмины всегда. `member` можно разрешить через
  `[rooms.permissions]`.
- Определения задач хранятся в SQLite (`scheduled_task_defs`) или
  `data/state/dynamic_tasks.json` для filesystem-backend; состояние запусков —
  в scheduler-хранилище.
- Missed-уведомления хранятся в `data/state/missed_reminders.json`; occupancy
  комнат — в `data/state/room_presence.json`. Generic room-presence triggers
  запланированы на следующий этап.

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
- MUC occupancy отслеживается отдельно для missed-reminder и room-триггеров.
- Состояние в `data/state/presence.json`.

### Room presence triggers

Статус: ✅.

```toml
[[room_presence_triggers]]
id = "alice_birthday"
room_jid = "room@conference.example.com"
nick = "Alice"
recurrence = "once"
start_at = "2026-12-01T06:00:00+03:00"
end_at = "2026-12-01T12:00:00+03:00"
prompt = "Поздравь {nick} с днём рождения."
```

- Срабатывает только на реальный `join`, не на initial occupant sync и не если
  цель уже была в комнате к началу окна.
- Поддержаны `once`, `daily`, `weekly`.
- `daily`/`weekly` используют `window_start`/`window_end`; для weekly —
  `weekdays = ["mon"]`; окна не должны пересекать полночь.
- Для daily/weekly — не более одного срабатывания за календарный день.
- `nick` и/или `jid`; `min_affiliation` — необязательный фильтр.
- `{nick}`, `{jid}`, `{room}`, `{affiliation}` подставляются в prompt.
- Ответ доставляется в ту же комнату.
- Динамические триггеры создаются tool `room_presence_trigger` (create/list/
  delete), вручную — `/triggers` и `/trigger delete <id>`.
- Право `manage_triggers` по умолчанию owner+admin; меняется через
  `/permission set manage_triggers ...` или `room_permissions`.
- Удалить динамический триггер может его создатель или модератор комнаты
  (`owner`/`admin`/ботадмин). Чужой `member` с правом `manage_triggers`
  получает отказ. Владелец — стабильный ключ: real JID (`jid:…`), XEP-0421
  occupant ID (`occ:…`) или legacy real JID; анонимный ник без XEP-0421 не
  считается доказательством владения (fail-closed).
- State: `data/state/room_presence_triggers.json`,
  `data/state/room_trigger_state.json`, occupancy — `data/state/room_presence.json`.
### HTTP Upload (`upload_text_file`)

Статус: ✅ (XEP-0363 + OOB XEP-0066).

```toml
[skills.http_upload]
enabled = true
max_bytes = 1048576       # 1 MiB; range 64 KiB..5 MiB
allow_private = false
allow_public_rooms = false
timeout = 30.0
```

- Универсальный tool `upload_text_file(filename, content, content_type="text/plain")`
  выгружает сгенерированный UTF-8 текст через HTTP Upload сервис XMPP-аккаунта и
  сразу отправляет OOB-вложение в текущий DM/PM (в публичную комнату — только
  при `allow_public_rooms = true`).
- Поддерживаемые типы: `text/plain`, `text/markdown`, `text/csv`,
  `application/json`; лимит — `min(max_bytes, max-file-size сервера)`.
- Имя файла — только basename до 120 символов, без `/`, `\`, control-символов.
  Локальные пути и произвольные URL не принимаются; локальный файл не создаётся.
- Сервис ищется через XEP-0030 (`store/file`, `urn:xmpp:http:upload:0`), слот
  запрашивается по XEP-0363. HTTP PUT идёт через `SafeFetcher` (SSRF, без
  redirects, лимит размера), заголовки слота не логируются.
- Содержимое проверяется на `looks_like_secret()` и известные `Redactor`-секреты.
  Содержимое файла не пишется в XMPP body, лог или OOB — в чат уходит только
  URL + имя файла.
- Ошибки локализованы (`upload.error.*`): сервер не поддерживает XEP-0363,
  слишком большой файл (с размерами), пустое содержимое, секрет, имя/тип,
  отказ слота, небезопасный URL, HTTP-ошибка, ошибка доставки; модель должна
  передать причину пользователю.
- Сценарий: `ttrss(unread_digest)`/`nextcloud(birthdays)` → модель формирует
  текст → `upload_text_file("birthdays.txt", content)`.

### Рендер схем и диаграмм (`render_schematic`, `render_diagram`)

Статус: ✅ для PNG; SVG отложен (см. ниже).

```toml
[skills.render]
enabled = true
schematic_enabled = true
diagram_enabled = true
allow_public_rooms = false
deliver_oob = false
max_output_bytes = 5242880
max_dimension = 4000
max_source_bytes = 200000
schematic_timeout = 20.0
diagram_timeout = 15.0
upload_timeout = 30.0
schematic_max_elements = 200
diagram_max_nodes = 300
diagram_max_edges = 600
diagram_max_input_bytes = 200000
diagram_dpi = 150
schematic_dpi = 200
cache_max_entries = 256
font = "DejaVu Sans"
work_dir = ""                # пусто = <data_dir>/state/render; вне /tmp
python_venv = ""             # пусто = автоопределение venv агента (sys.prefix)
```

Установка: `pip install -e ".[render]"` (Pillow + зафиксированный
`schemdraw[matplotlib]==0.23`) и `apt install graphviz` (бинарник `dot`).
Для schemdraw также нужны `bubblewrap` (`bwrap`), `prlimit`, `timeout`,
`/proc/sys/kernel/unprivileged_userns_clone = 1`, отсутствие ограничения
`apparmor_restrict_unprivileged_userns = 1` и каталог со шрифтами DejaVu.
Python выбирается так: явный `[skills.render].python_venv`, иначе активный
venv агента (`sys.prefix` с `pyvenv.cfg`), иначе системный `python3`.
Выбранный venv монтируется **только read-only** в `/opt/render-venv`, а
интерпретатор запускается как `/opt/render-venv/bin/python -I`; остальной
`/home` и каталог проекта в песочницу не попадают. Если venv не используется,
нужен системный `python3`, умеющий импортировать `schemdraw` и `matplotlib`.
Preflight проверяет импорт и шрифты выбранным интерпретатором внутри bwrap при
старте и повторно после ошибок песочницы; при сбое инструмент возвращает
локализованную `sandbox_unavailable` и не запускает код напрямую. Внутри
bwrap доступны только read-only `/usr`, `/lib`, `/lib64`, `/etc/fonts`,
`/etc/ld.so.cache`, выбранный venv в `/opt/render-venv`, `/proc`, новый `/dev`,
private `/tmp` и единственный записываемый `/work`.

- `render_schematic(source, format="png")` — исполняет schemdraw-скрипт в
  `bwrap --unshare-all` (`--die-with-parent`, `--new-session`, `--clearenv`),
  без сети, с `prlimit` (512 МБ, CPU 20 с, nofile 256, nproc 64) и
  `timeout --kill-after=2 20`. Исходник и worker временно кладутся в
  `render.XXXXXX` внутри `work_dir`, каталог удаляется после рендера;
  осиротевшие каталоги чистятся при старте. AST-белый список импортов:
  `schemdraw`, `matplotlib`, `math`.
- `render_diagram(source, format="png", engine="dot")` — DOT-исходник
  проходит санитизацию до запуска `dot`: запрещены `image`, `shapefile`,
  `fontpath`, `fontnames`, `href`, `URL`, `target`, `stylesheet`, HTML
  `<IMG>`/`<A>`, `DOCTYPE`/`ENTITY`, `<script>` и `on*`. Лимиты: 300 узлов,
  600 рёбер, вход 200 КБ, 15 с, 512 МБ; движок только `dot`.
- Оба инструмента возвращают `url`, `mime`, `width`, `height`, `bytes`,
  `cached`; по умолчанию в чат уходит **ссылка**, без OOB-вложения
  (`deliver_oob = false`). Публичные комнаты отключены по умолчанию.
- Имя файла генерируется сервером как `<schematic|diagram>-<8hex>.png`;
  модель не задаёт путь, имя или URL. Файлы не перезаписываются; в пределах
  сессии одинаковый исходник даёт тот же URL и `cached=true` (in-memory
  LRU-кэш без хранения байтов/исходника).
- PNG: белый фон без прозрачности, schemdraw DPI ≥ 200, Graphviz DPI ≥ 150;
  холст ≤ 4000×4000, файл ≤ 5 МБ; пустой/битый результат и таймаут — ошибка
  без ссылки. STDOUT-байты и содержимое исходника не попадают в логи,
  сессию или LLM; логируются только SHA-256 исходника, формат, размеры,
  байты и URL.
- Ошибки локализованы (`render.error.*`); ошибки загрузки используют
  `upload.error.*`.
- **SVG пока не реализован** (осознанно отложен): `format="svg"` отклоняется
  схемой аргументов/ошибкой `unsupported_format`; санитизация SVG будет
  добавлена следующим этапом.

### Tiny Tiny RSS

Статус: ✅ (базовая интеграция).

```toml
[skills.ttrss]
enabled = true
allow_private = false   # true для LAN/self-hosted
timeout = 20.0
max_items = 50
min_poll_interval = 300
```

- Подключение настраивается через tool `ttrss` в DM (личный scope) или в PM
  конференции (scope комнаты). В PM менять/удалять/писать может только
  owner/admin (`manage_ttrss`); читать список лент и дайджест может любой
  авторизованный участник. В публичной комнате tool недоступен.
- Пароль не передаётся в LLM: `configure`/`update` запрашивает его следующим
  сообщением, runtime перехватывает его до сессии/LLM, сохраняет в
  `data/state/ttrss_accounts.json` (права `0600`) и регистрирует в `Redactor`.
- `status` показывает host/username, live-проверку, версию и API level; пароль
  не раскрывается.
- API: `login`/`sid`, `getFeeds`, `getCategories`, `getHeadlines`,
  `subscribeToFeed`, `unsubscribeFeed`, `updateArticle`, `catchupFeed`.
  Категории add/remove поддерживаются только если API-плагин TTRSS их
  предоставляет; иначе возвращается ошибка.
- Watches: `watch_create`/`list`/`delete`, polling worker, дедупликация по
  article ID, baseline при создании. По умолчанию для комнаты — публичный канал;
  `deliver="pm"` — в PM создателя через `room/nick`.
- State: `data/state/ttrss_accounts.json`, `data/state/ttrss_watches.json`.

### Nextcloud

Статус: ✅ (CardDAV-контакты, `VEVENT`/`VTODO`, RRULE, напоминания с `VALARM`, Nextcloud Notes).

```toml
[skills.nextcloud]
enabled = true
allow_private = false   # true для LAN/self-hosted
timeout = 20.0
poll_interval = 60
lookahead_days = 7
max_note_chars = 200000     # лимит содержимого заметки
search_max_notes = 500      # максимум заметок при локальном поиске
```

- Подключение настраивается через tool `nextcloud` только в DM (личный scope)
  или в PM конференции (общий scope комнаты). `status`, `configure`, `update`,
  `remove` и управление access/Hats доступны только в DM/PM и требуют
  `manage_nextcloud` для комнатного аккаунта.
- В публичной комнате data-действия (контакты, календарь, задачи, заметки)
  доступны только после явного `set_public_access enabled=true` в PM и
  работают с тем же общим аккаунтом комнаты. По умолчанию публичный доступ
  выключен. Уровни `none`/`read`/`full`, роли и Hats применяются одинаково в
  PM и публичной комнате; гости (`none`) доступа не получают.
- Пароль — app password, вводится следующим сообщением, перехватывается до
  LLM/сессии, хранится в `data/state/nextcloud_accounts.json` (`0600`) и
  регистрируется в `Redactor`.
- `configure`/`update` должен использовать точный логин Nextcloud, который
  назвал пользователь; агент не подставляет XMPP JID/email вместо него.
  Запрос пароля показывает URL и username; `/cancel`, `cancel`, `отмена`
  отменяют ожидание пароля (в DM и MUC PM) и позволяют изменить данные.
  Ошибка 404 очищает pending и просит проверить логин/URL, 401/403 оставляет
  ожидание для повторной попытки пароля.
- При подключении выбираются первая адресная книга и первый календарь с
  `VEVENT`; `list_addressbooks`/`set_addressbook` и
  `list_calendars`/`set_calendar` позволяют переключать их.
- Контакты: `list_contacts`/`get_contact`/`add_contact`/`update_contact`/
  `delete_contact`; `BDAY` поддерживает `YYYY-MM-DD` и `--MM-DD`.
  `birthdays` показывает ближайшие ДР, `remind_birthday` создаёт ежегодную
  задачу через `ScheduleService` в текущем канале (по умолчанию 09:00;
  29 февраля — 28 февраля); в публичной комнате для этого дополнительно нужно
  право `manage_public_tasks` и задача создаётся публичной.
- Календарь: `list_events`/`add_event`/`delete_event` для `VEVENT`.
  `add_event` без `remind_before_minutes` не создаёт `VALARM`; при указании
  добавляет `VALARM TRIGGER:-PT<N>M`.
- Задачи (Nextcloud Tasks): отдельный `task_calendar` (первый календарь с
  `VTODO`, переключение `list_task_calendars`/`set_task_calendar`).
  Действия: `list_tasks`, `add_task`, `update_task`, `complete_task`,
  `delete_task`. Завершённые задачи скрыты из списка по умолчанию и не
  уведомляют. `complete_task` завершает всю серию RRULE.
- Date-only `DUE` с напоминанием: `DUE` остаётся date-only, напоминание
  считается от fallback `09:00` локального времени; ответ содержит
  `time_fallback=true` и подсказку установить точное время.
- Nextcloud Notes (REST API приложения Notes, `/index.php/apps/notes/api/v1/`):
  - `list_notes` (метаданные, `category`, `favorite_only`, `limit` 1–100),
    `get_note`, `create_note`, `update_note`, `delete_note`,
    `list_note_categories`;
  - `list_notes(query=...)` — локальный поиск по title/content с ограничением
    `search_max_notes`; возвращает метаданные + короткий snippet, без полного
    содержимого (для полного — `get_note`);
  - `update_note` использует `If-Match`/ETag: при отсутствии `etag` сначала
    читает заметку; при `412` возвращает понятную ошибку конфликта;
  - title/content/category/favorite; `max_note_chars` ограничивает содержимое;
  - Notes API доступен в DM, PM и (после `set_public_access enabled=true`)
    в публичной комнате: чтение требует `read`, создание/изменение/удаление —
    `full` по ресурсу `notes`; `manage_nextcloud` нужен для настройки аккаунта
    и управления access, но не для записи при выданном `full`; вложения
    Notes API v1.4 — следующим этапом;
  - ошибки: Notes not installed, note not found, read-only, 412 conflict,
    507 storage, 400/401/network, invalid response — локализованы;
  - содержимое заметок — untrusted/fenced.
- RRULE: `FREQ` (`DAILY`/`WEEKLY`/`MONTHLY`/`YEARLY`), `INTERVAL`, `COUNT`,
  `UNTIL`, `BYDAY` (включая `1FR`/`-1FR`), `BYMONTHDAY`, `BYMONTH`, `WKST`;
  также `EXDATE`, `RDATE`, `RECURRENCE-ID`. Неподдерживаемые части
  (`BYSETPOS`, `BYHOUR`, `BYMINUTE`, `BYSECOND`) отклоняются. Время
  разворачивается в локальной timezone с пересчётом в UTC.
- Polling worker уведомляет только о событиях/задачах с явным `VALARM` (включая
  созданные ботом), разворачивает RRULE-вхождения, пропускает completed
  VTODO, дедуплицирует по component/календарю/UID/вхождению/времени и
  доставляет в сохранённый канал (room/pm/dm) или default scope. События из
  UI с настроенным напоминанием тоже поддерживаются; календарные
  события-ДР не дублируют contact `BDAY`. Из PM можно выбрать `deliver="room"`
  или `deliver="pm"`; из публичной комнаты напоминания доставляются только в
  комнату (`deliver="pm"` отклоняется).
- Уровни доступа комнаты: `contacts`/`calendar`/`tasks`/`notes` ×
  `none`/`read`/`full`. По умолчанию `owner`/`admin` — `full`, `member` —
  `read`, `none` — `none`, ботадмин — `full`. Hats-правила повышают уровень
  (до `max` с ролью) и никогда не понижают. В публичной комнате уровни
  применяются после включения `public_enabled`.
- Управление доступом — tool `nextcloud` в PM:
  `list_access`, `set_access resource, level, role|hat`,
  `reset_access [resource] [role|hat]`, `list_room_hats`,
  `set_public_access enabled`; требуется `manage_nextcloud`. Пример:
  `set_access(resource="notes", hat="Редактор", level="full")`,
  `set_public_access(enabled=true)`. `reset_access` не меняет публичный флаг.
  Hats читаются из XEP-0317 presence (`urn:xmpp:hats:0`), только чтение;
  title/URI матчатся, неоднозначный title требует URI.
- Публичный доступ по умолчанию выключен; включает только owner/admin/ботадмин
  через `set_public_access` в PM. `configure`/`update`/`remove`/`status` и
  access-действия из публичной комнаты отклоняются.
- HTTP-клиент `SafeFetcher` намеренно **stateless по cookie**: сессионные
  cookie не сохраняются и не отправляются, заголовок `Cookie` удаляется из
  исходящих запросов, включая переданный снаружи `httpx.AsyncClient`. Это
  предотвращает ситуацию, когда `nc_session_id` от Notes API превращает
  последующий DAV/OCS запрос с `Authorization: Basic` в браузерную сессию и
  Nextcloud отвечает `401 CSRF check not passed`. Все API-запросы используют
  только явные заголовки авторизации.
- Диагностика: action `doctor` (DM/PM) независимо проверяет `GET /status.php`,
  OCS `GET /ocs/v2.php/cloud/user?format=json` (`OCS-APIRequest: true`),
  Notes API (`GET /index.php/apps/notes/api/v1/notes?exclude=content&chunkSize=1`),
  `PROPFIND` principals, CardDAV и CalDAV и возвращает JSON-матрицу
  `layer/method/path/status/ok/auth_header_present/reason/error`. Ошибки HTTP
  содержат метод, путь, статус и признак наличия `Authorization` (без
  значения); `401/404/405/429`, `csrf_rejected` и `server_error` различаются.
  Notes `5xx` классифицируется как серверная ошибка Notes (отдельный дефект
  приложения Nextcloud), а не как неверный пароль; для разбора смотри
  `nextcloud.log` по `app=notes`. Debug-лог `agent.net.fetch` и
  `agent.nextcloud.client` пишет method/path/status, `auth_header_present` и
  `cookie_names` (без значений, query и заголовков); у stateless DAV/OCS
  запросов `cookie_names=[]`. При ошибке DAV `status` дополнительно проверяет
  Notes API и подсказывает `doctor`.
- Валидация креденшла при `configure`/`update`/CLI выполняется stateless
  OCS-запросом cloud/user, затем DAV discovery; аккаунт записывается только
  после успешных проверок. `Notes API 500` не мешает проверке DAV-креденшла и
  классифицируется отдельно.
- `configure` с `keep_password=true` при `401` сообщает, что сохранённый
  credential отклонён сервером, и требует `keep_password=false` с новым app
  password; аккаунт при этом не перезаписывается. При `401` интерактивный
  `configure` оставляет ожидание пароля для повторной попытки; `404` очищает
  pending.
- Неинтерактивная установка app password (CLI, без XMPP/LLM):
  ```bash
  printf '%s' "$NC_APP_PASSWORD" | \
    python -m agent --config config/agent.toml --set-nextcloud-secret \
    --jid alice@example.com --base-url https://nc.example --username rain \
    --password-stdin
  ```
  Вместо stdin можно указать `--password-file PATH` (обычный файл с правами
  `0600`); для общего аккаунта комнаты используйте `--room room@conference.example`.
  Значение пароля не принимается аргументом CLI, не печатается и проверяется
  через DAV; успешный аккаунт сохраняется в `nextcloud_accounts.json` (0600).
- State: `data/state/nextcloud_accounts.json` (0600),
  `data/state/nextcloud_reminder_state.json`,
  `data/state/nextcloud_access.json`.

### Email (IMAP/POP3/SMTP)

Статус: ✅ (IMAP/POP3 чтение, SMTP отправка, watches, digest, reply tracking, XEP-0317 Hats; OAuth2 и бинарные вложения — staged).

```toml
[skills.email]
enabled = true
allow_private = false       # true для LAN/self-hosted
timeout = 20.0
poll_interval = 30
min_poll_interval = 300
track_poll_interval = 300
max_watches = 50
max_tracks = 100
reply_track_days = 30
confirm_send = true         # интерактивная отправка требует подтверждения
max_message_bytes = 2097152
max_body_chars = 30000
max_attachment_bytes = 524288
max_attachment_chars = 12000
max_recipients = 10
max_outbound_body_chars = 100000
max_outbound_attachments = 5
max_outbound_attachment_bytes = 1048576
```

- Подключение настраивается в DM (личный scope) или PM конференции
  (общий аккаунт комнаты): `configure` принимает email, username, `protocol`
  (`imap`/`pop3`), `incoming_host/port/security`, `smtp_host/port/security`,
  `display_name`, `default_folder`; app password вводится следующим сообщением,
  перехватывается до LLM/сессии, хранится в `email_accounts.json` (`0600`) и
  регистрируется в `Redactor`. Пароль не принимается в аргументах tool.
- TLS обязателен: только `ssl` или `starttls` с проверкой сертификата; plaintext
  и OAuth2 не поддерживаются. Хосты проходят SSRF-проверку, `allow_private=true`
  — только явный административный флаг. Настройка проверяет IMAP/POP3 login и
  SMTP AUTH без отправки тестового письма.
- `status`, `configure`, `update`, `remove` доступны только в DM/PM; в комнате
  требуют `manage_email` (owner/admin/ботадмин). `update` меняет несекретные
  поля и `allow_unattended_send`, сохраняя пароль.
- Чтение (`inbox=read`): `list_folders`, `list_messages` (folder/query/unread/
  since/until/limit), `get_message`, `digest`. `get_message` возвращает текст
  тела и текст текстовых вложений; HTML извлекается в безопасный текст,
  вложения ограничиваются по размеру/числу и феnсятся вместе с письмом.
- Изменение (`inbox=full`): `mark_read`/`mark_unread`, `move_message`,
  `delete_message` (для IMAP); POP3 поддерживает чтение, отправку и
  reply-tracking, но не папки/флаги/move/delete.
- Отправка (`send=full`): `send` и `reply` с получателями `to/cc/bcc`, темой,
  телом и inline-вложениями `{filename, content, content_type}` только
  `text/plain`, `text/markdown`, `text/csv`, `application/json`. Вложения
  ограничены по размеру/количеству; исходящие данные проверяются на известные
  секреты и признаки секретов; CRLF/header injection отклоняются. `reply`
  подставляет `Re:`, `In-Reply-To` и `References`.
- Подтверждение: при `confirm_send = true` интерактивный `send`/`reply` требует
  `yes/no`-подтверждения (pending-action в scope, как для других skills).
  Scheduled/webhook/trigger-ходы помечены `unattended`; отправка из них
  разрешена только при `allow_unattended_send=true` у аккаунта (по умолчанию
  false), иначе возвращается ошибка без pending. `allow_unattended_send`
  меняется в DM/PM через `update`.
- `digest` возвращает детерминированную сводку писем по папке/запросу/периоду
  (fenced untrusted); для ежедневного дайджеста можно использовать
  `schedule_task` с prompt, вызывающим `email digest`.
- `watch_create`/`watch_list`/`watch_delete` (folder/query, `interval_seconds` >=
  `min_poll_interval`, доставка room/pm/dm): первый poll запоминает baseline без
  уведомлений, новые письма определяются по UIDVALIDITY/UID или POP3 UIDL и
  Message-ID; уведомление содержит отправителя, тему и дату, редактируется
  `Redactor` и ограничено по длине. В комнате watches требуют `manage_email`;
  в публичной комнате доставка только в комнату.
- `track_reply=true` у `send`/`reply` сохраняет Message-ID, получателей, тему
  и канал доставки (`email_tracking.json`). Poller сверяет `In-Reply-To` и
  `References` входящих с отслеживаемым Message-ID; после успешной доставки
  уведомления трек закрывается; срок хранения — `reply_track_days`. Из DM
  уведомление идёт в DM, из PM — в PM, из публичной комнаты — только в комнату.
- Права комнаты: `email_access.json`, ресурсы `inbox` и `send`, уровни
  `none`/`read`/`full`, дефолты owner/admin `full`, member `read` (отправка
  только при `full`), none `none`, ботадмин `full`; Hats только повышают.
  Управление — PM-only: `list_access`, `set_access`, `reset_access`,
  `list_room_hats`, `set_public_access enabled` при `manage_email`. Публичный
  MUC по умолчанию выключен; после включения ему доступны data-действия и
  watches (доставка только в комнату), а setup/status/access остаются PM-only.
- Смешанный сценарий: в DM-задании `schedule_task` агент может за один ход
  вызвать `ttrss`, затем `nextcloud` (email контакта), затем `email send` с
  inline-вложением и `track_reply=true`; reply-watcher уведомит автора. В
  комнатных scheduled-задачах текущий контекст остаётся fail-closed
  (`affiliation=""`), поэтому общие комнатные аккаунты там не используются.
- State: `data/state/email_accounts.json` (0600),
  `data/state/email_access.json`, `data/state/email_watches.json`,
  `data/state/email_tracking.json`.

### Личные сообщения в конференции (MUC PM)

Статус: ✅.

- Входящие `chat`-сообщения от `room@server/nick` обрабатываются как PM, а не DM.
- Ответ всегда уходит на `room@server/nick`, даже если real JID известен.
- Для идентичности используется XEP-0421 (`urn:xmpp:occupant-id:0`), если комната его объявляет; иначе fallback: real JID для non-anonymous, ник для anonymous.
- PM-сессия и PM-память хранятся отдельно: `rooms/<room>/pm/<identity>`.
- PM видит публичную память/последние публичные сообщения комнаты; публичная комната не видит PM-память.
- `/new`, `/reset`, `/forget` в PM работают только с PM-сессией/памятью.
- Задачи из PM по умолчанию приватные; `schedule_task(..., visibility="room")` создаёт публичную задачу при праве `manage_public_tasks`.
- `room_presence_trigger` из PM создаёт публичный триггер при праве `manage_triggers`.
- PM-задача после смены ника ищет актуальный ник по occupant ID, иначе использует последний известный ник.
- Для MUC PM отправляются XEP-0085 chat states: `composing` перед обработкой,
  `active` после ответа, `paused` при `None`/ошибке. Slash-команды не отправляют
  `composing`.

- `room_presence_lookup` / `/lastseen <nick|jid>` возвращает сведения о
  присутствии в текущей комнате. Если участник сейчас в комнате — «сейчас, с ...»;
  если отсутствует — показывает и последнее присутствие, и время выхода
  (`last_present_at` / `last_leave_at`).
- Occupancy хранит `first_seen`, `last_seen`, `last_join_at`, `last_leave_at`,
  `last_present_at`. Глобальная история online/offline не ведётся.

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

## Справочник параметров

Формат таблиц: **параметр** — тип/default — что делает — статус/ограничения.
Статусы: ✅ работает, 🚧 объявлено, но пока не подключено/зарезервировано,
🧪 экспериментально.

### `[xmpp]`

| Параметр | Default | Что делает | Статус |
| --- | --- | --- | --- |
| `mode` | `"c2s"` | `c2s` или `component` (XEP-0114) | ✅ |
| `jid` | `""` | JID аккаунта для C2S | ✅ |
| `password` | `""` | Пароль C2S | ✅ |
| `component_jid` | `""` | JID компонента | ✅ |
| `secret` | `""` | Секрет компонента | ✅ |
| `host` / `port` | `""` / `0` | Явный адрес сервера; оба должны быть заданы | ✅ |
| `starttls` | `true` | Включить STARTTLS | ✅ |
| `verify_tls` | `true` | Проверять TLS-сертификат | ✅ |
| `resource` | `"ai-agent"` | Ресурс JID (если не задан в `jid`) | ✅ |
| `nickname` | `"AI-Agent"` | Ник по умолчанию для `/join` | ✅ |
| `reconnect` | `true` | Автоматический reconnect после разрыва XMPP | ✅ |
| `reconnect_base_seconds` | `1.0` | Базовая задержка reconnect | ✅ |
| `reconnect_max_seconds` | `300.0` | Максимальная задержка reconnect | ✅ |
| `connection_timeout` | `30.0` | Таймаут подключения и MUC join | ✅ |
| `keepalive_interval` | `60.0` | Интервал XEP-0199 ping (0 — выключить) | ✅ |
| `keepalive_timeout` | `20.0` | Таймаут ответа на ping | ✅ |

### Reconnect и keepalive

- После установленной XMPP-сессии разрыв `disconnected` запускает один
  reconnect-супервизор: задержки `reconnect_base_seconds`, затем ×2 до
  `reconnect_max_seconds` (по умолчанию 1 → 2 → 4 … 300 с).
- После `session_start` заново отправляется presence, PEP/PubSub-подписки и
  выполняется вход во все комнаты; backoff сбрасывается.
- XEP-0199 ping отправляется каждые `keepalive_interval` секунд с таймаутом
  `keepalive_timeout`; при неудаче соединение аварийно закрывается и запускается
  тот же reconnect. `keepalive_interval = 0` отключает ping.
- Штатный shutdown (`disconnect()`) отменяет reconnect и не переподключается.

### `[security]`

| Параметр | Default | Что делает | Статус |
| --- | --- | --- | --- |
| `allowed_jids` | `[]` | Точный allowlist JID | ✅ |
| `allowed_domains` | `[]` | Allowlist доменов | ✅ |
| `allow_wildcard` | `false` | Разрешить `"*"` в доменах | ✅ |
| `dev_command_jids` | `[]` | Ботадмины (dev-команды) | ✅ |
| `allow_raw_xml` | `false` | Разрешить admin-only `/raw` диагностику | ✅ |
| `subscription_policy` | `"approve_allowed"` | `approve_allowed` / `ignore` / `reject_all` | ✅ |
| `request_presence_subscription` | `false` | Встречный subscribe после входящего approve | ✅ |
| `require_tls` | `true` | Требовать TLS (STARTTLS) для C2S-сессии | ✅ (component не проверяется) |
| `[security.confirmations]` | `{}` | Skill → нужен confirm | ✅ |

Пустой allowlist при загрузке отклоняется: бот не должен стартовать «для всех».

`security.require_tls = true` (по умолчанию) требует `[xmpp].starttls = true` в
C2S-режиме и проверяет, что сессия действительно установлена поверх TLS;
незашифрованная сессия отклоняется до `session_start`/presence. Для component
режима флаг не применяется (XEP-0114 рассчитан на доверенный линк).

### `[agent]`

| Параметр | Default | Что делает | Статус |
| --- | --- | --- | --- |
| `name` | `"AI Agent"` | Имя в system prompt | ✅ |
| `max_tool_rounds` | `10` | Лимит tool-раундов | ✅ |
| `identity_file` | `""` | Файл с identity-текстом в prompt | ✅ |
| `language` | `"en"` | Язык команд/сообщений (`en`, `ru`) | ✅ |

### `[llm]`, `[llm.tiers]`, `[llm.agents.*]`

Подробно разобраны в разделе [LLM, tiers и провайдеры](#llm-tiers-и-провайдеры).
Кратко: `provider`, `base_url`, `api_key`, `model`, `max_tokens`,
`temperature`, `request_timeout`, `dm_history_token_budget`,
`muc_history_token_budget`, `system_prompt`, `tiers.{light,standard,heavy,vision}`,
`agents.<id>.{model,persona,skills,max_tokens,max_tool_rounds,description}`.

`[llm.agents.<id>].description` выводится в tool description `spawn_agent`
рядом с именем агента; пустое значение просто не добавляется.

### `[quotas]`

| Параметр | Default | Что делает |
| --- | --- | --- |
| `enabled` | `false` | Включить квоты |
| `daily_tokens` | `100000` | Глобальный дневной лимит (0 = без лимита) |
| `per_user_daily_tokens` | `20000` | Личный дневной лимит |
| `on_exceed` | `"reject"` | `reject` или `fallback_light` |

Учёт в `data/state/agent.db` (SQLite backend) или `data/state/usage.db`
(filesystem backend); `fallback_light` использует tier `light` и
отклоняет запрос, если tier не задан.

### `[costs]`

| Параметр | Default | Что делает |
| --- | --- | --- |
| `enabled` | `false` | Включить учёт USD |
| `models.<model>.input_per_million` | `0.0` | Цена за 1M входных токенов |
| `models.<model>.output_per_million` | `0.0` | Цена за 1M выходных токенов |

Неизвестная модель → стоимость 0; токены всё равно учитываются.

### `[deferred]`

| Параметр | Default | Что делает |
| --- | --- | --- |
| `enabled` | `true` | Включить очередь отложенной доставки |
| `max_attempts` | `5` | Попыток до отбрасывания |
| `base_delay_seconds` | `30.0` | Базовая задержка backoff |
| `max_delay_seconds` | `3600.0` | Максимальная задержка |
| `retention_days` | `7` | Хранение старых задач |
| `tick_seconds` | `15.0` | Период worker’а |

### `[personas]`

| Параметр | Default | Что делает | Статус |
| --- | --- | --- | --- |
| `allow_user_personas` | `true` | Разрешить создание personas | ✅ |
| `max_user_personas` | `5` | Лимит локальных personas | ✅ |
| `default_persona` | `"general-assistant"` | Persona по умолчанию | ✅ |

`persona.toml` → `[persona.defaults].max_tokens_per_message` (256–32768,
по умолчанию 8192) применяется как потолок вывода на каждый LLM-вызов:
фактический лимит — `min([llm].max_tokens, persona.max_tokens_per_message)`.
То же ограничение действует для sub-agent с выбранной persona. В
`/persona list` показываются `name`/`description` из `persona.toml`; при
создании через `persona_create` можно передать `max_tokens_per_message`.

### `[attachments]`

| Параметр | Default | Что делает |
| --- | --- | --- |
| `enabled` | `true` | Обрабатывать OOB-вложения |
| `max_size_mb` | `25` | Лимит размера |
| `download_timeout` | `30.0` | Таймаут скачивания |
| `max_image_size_mb` | `10` | Лимит размера изображения (1–100) |
| `max_images_per_message` | `4` | Лимит изображений на сообщение/ход (1–20) |
| `image_timeout` | `15.0` | Таймаут загрузки изображения (1–120 с) |
| `image_max_redirects` | `3` | Максимум redirect-хопов изображения (0–10) |
| `image_max_dimension` | `1568` | Максимальная сторона после resize (256–4096) |
| `allow_private` | `false` | Разрешить LAN/private URL для изображений |
| `temp_dir` | `""` | Каталог временных файлов; пусто = system temp |

### `[skills]`

| Параметр | Default | Что делает |
| --- | --- | --- |
| `enabled` | `[]` | Список разрешённых skills; пусто = все зарегистрированные |
| `web_search` | `{}` | Настройки web_search |
| `github` | `{}` | Настройки GitHub |
| `url_fetch` | `{}` | Настройки URL fetching (см. ниже) |
| `rest` | `{}` | Declarative REST-скиллы |
| `capabilities` | `{}` | Per-skill capability policy |

#### `[skills.url_fetch]`

| Параметр | Default | Что делает |
| --- | --- | --- |
| `enabled` | `true` | Регистрировать skill; `false` полностью убирает его |
| `max_chars` | `12000` | Лимит извлечённого текста на fetch (500–60000); ограничивает и аргумент `max_chars` |
| `allow_private` | из `[attachments]` | Разрешить image URL на LAN/private адреса |

Ограничения по хостам по-прежнему задаются через `[skills.capabilities.url_fetch]`.

#### `[skills.render]`

| Параметр | Default | Что делает |
| --- | --- | --- |
| `enabled` | `true` | Включить оба render-инструмента (нужен `[skills.http_upload]`) |
| `schematic_enabled` | `true` | Регистрировать `render_schematic` |
| `diagram_enabled` | `true` | Регистрировать `render_diagram` |
| `allow_public_rooms` | `false` | Разрешить рендер в публичных комнатах |
| `deliver_oob` | `false` | Дополнительно отправлять OOB-вложение (иначе только ссылка) |
| `max_output_bytes` | `5242880` | Лимит PNG (1..5 МиБ) |
| `max_dimension` | `4000` | Максимальная сторона PNG (1..4000) |
| `max_source_bytes` | `200000` | Лимит исходника schemdraw |
| `schematic_timeout` | `20.0` | Таймаут рендера схемы, с |
| `diagram_timeout` | `15.0` | Таймаут Graphviz, с |
| `upload_timeout` | `30.0` | Таймаут выгрузки, с |
| `schematic_max_elements` | `200` | Максимум элементов schemdraw |
| `diagram_max_nodes` | `300` | Максимум узлов DOT |
| `diagram_max_edges` | `600` | Максимум рёбер DOT |
| `diagram_max_input_bytes` | `200000` | Максимум размера DOT |
| `schematic_dpi` | `200` | DPI PNG для schemdraw |
| `diagram_dpi` | `150` | DPI PNG для Graphviz |
| `cache_max_entries` | `256` | Размер in-memory кэша URL (0 = выключить) |
| `font` | `"DejaVu Sans"` | Шрифт с кириллицей для обоих рендереров |
| `work_dir` | `<data_dir>/state/render` | Host-каталог для bwrap `WORKDIR`; абсолютный путь вне `/tmp` |
| `python_venv` | `""` | Пусто = автоопределение venv агента (`sys.prefix`), иначе абсолютный путь к venv; монтируется read-only в `/opt/render-venv` |

#### `[skills.web_search]`

| Параметр | Default | Что делает |
| --- | --- | --- |
| `enabled` | `false` | Включить skill |
| `provider` | `"tavily"` | `tavily` или `perplexity` |
| `api_key` | `""` | Ключ провайдера (или env) |
| `max_results` | `5` | Лимит результатов |
| `model` | `"sonar"` | Модель Perplexity |

#### `[skills.github]`

| Параметр | Default | Что делает |
| --- | --- | --- |
| `enabled` | `false` | Включить read-only GitHub |
| `token` | `""` | Токен (или `GITHUB_TOKEN`) |
| `default_owner` | `""` | Owner по умолчанию |

#### `[skills.rest.<id>]`

| Параметр | Default | Что делает |
| --- | --- | --- |
| `name` / `description` | id | Отображение и tool description |
| `method` | `"GET"` | Только GET; write staged |
| `url` | — | Фиксированный абсолютный URL |
| `network` | — | Обязательный список `host:port`, должен включать host из `url` |
| `credential` | `[]` | Имена credentials |
| `query` | `{}` | Query-параметры с `${param:...}` |
| `headers` | `{}` | Заголовки с `${param:...}` / `${credential:...}` |
| `response_format` | `"json"` | `json` или `text` |
| `extract` | `""` | Dot-path к нужному полю JSON |
| `max_chars` | `12000` | Лимит вывода (500–60000) |
| `parameters.<name>` | — | `type` (`string`/`integer`/`boolean`), `required`, `default`, `max_length` |

`${credential:...}` разрешён только в headers. URL не может содержать
плейсхолдеры или credentials.

#### `[skills.capabilities.<skill>]`

Возможные capability: `network` (targets `host:port`), `credential` (имена),
`filesystem`, `schedule`, `state`, `xmpp`. Если секция задана, она заменяет
объявленные skill’ом capabilities и должна их покрывать, иначе конфиг падает.

### `[storage]`

| Параметр | Default | Что делает |
| --- | --- | --- |
| `backend` | `"filesystem"` | `filesystem` или `sqlite` |
| `data_dir` | `"data"` | Корень runtime-данных |
| `database` | `"state/agent.db"` | Путь SQLite-БД относительно `data_dir` |

### `[memory]`

| Параметр | Default | Что делает |
| --- | --- | --- |
| `prompt_entries` | `50` | Сколько последних/pinned записей попадает в system prompt |
| `recall_limit` | `200` | Лимит по умолчанию для `memory_recall` |

### `[logging]`

| Параметр | Default | Что делает |
| --- | --- | --- |
| `level` | `"INFO"` | Уровень логов |
| `json_logs` | `false` | JSON-формат |
| `file` | `"logs/agent.log"` | Файл текущей сессии; `""` отключает |

Старый лог при старте становится `logs/agent.log.1`.

### `[[rooms]]`

| Параметр | Default | Что делает |
| --- | --- | --- |
| `jid` | — | JID комнаты |
| `nick` | `"AI-Agent"` | Ник бота |
| `activation` | `"address"` | `ignore`, `address`, `mention` или `all` |
| `aliases` | `[]` | Дополнительные имена для `address`/`mention` |
| `history_token_budget` | `80000` | Бюджет контекста комнаты |
| `allowed_jids` | `[]` | Per-room allowlist реальных JID |
| `restrict_to_allowed_jids` | `false` | Строгий глобальный allowlist; анонимные denied |
| `min_affiliation` | `"member"` | Минимальная MUC affiliation без allowlist-режима: `none`, `member`, `admin`, `owner` |
| `password` | `""` | Пароль комнаты |
| `permissions` | `{}` | Per-room role overrides |

`[rooms.permissions]`: `reset_session`, `clear_memory`, `manage_persona`,
`change_mode`, `change_access`, `manage_triggers`, `manage_public_tasks`,
`manage_ttrss`, `manage_nextcloud`, `manage_email`, `change_permissions`,
`ignore_nicks`, `set_subject`, `invite`, `schedule_tasks`.
Значения — роли `owner`, `admin`, `member`; по умолчанию только `owner`
(кроме `schedule_tasks`, `manage_triggers`, `manage_public_tasks`, `manage_ttrss`, `manage_nextcloud` и `manage_email` — owner + admin);
ботадмины всегда.

Nextcloud access levels: `contacts`/`calendar`/`tasks`/`notes` имеют
уровни `none`/`read`/`full`; дефолты `owner`/`admin` = `full`, `member` =
`read`, `none` = `none`, ботадмин = `full`. Role-overrides, Hats-правила и
флаг `public_enabled` (по умолчанию выключен) хранятся в
`data/state/nextcloud_access.json`; hats только повышают уровень. Управление —
`nextcloud` action `set_access`/`reset_access`/`list_access`/
`list_room_hats`/`set_public_access` в PM при `manage_nextcloud`;
`manage_nextcloud` не даётся hats. В публичной комнате доступны только
data-действия после включения `public_enabled` и `remind_birthday` при
дополнительном `manage_public_tasks`.
Runtime-изменения прав хранятся в `data/state/room_permissions.json`; сам
`change_permissions` через `/permission` не меняется.

Email access levels: `inbox` и `send` имеют уровни `none`/`read`/`full`;
дефолты owner/admin = `full`, member = `read`, none = `none`, ботадмин =
`full`. Hats только повышают уровень; флаг `public_enabled` по умолчанию
выключен. Управление — `email` actions `set_access`/`reset_access`/
`list_access`/`list_room_hats`/`set_public_access` в PM при `manage_email`;
в публичной комнате после включения доступны data-действия и watches с
доставкой в комнату, setup/status/access остаются PM-only.

### `[[tasks]]`, `[[presence_triggers]]`, `[[room_presence_triggers]]`

`[[tasks]]`: `id`, `prompt`, `jid` или `room_jid`, ровно один из `schedule`
(cron), `interval_seconds`, `run_at`, плюс `enabled`, необязательный
`timezone`, `notify_if_away`, `notify_jid`, `notify_nick`, `pm_nick`,
`pm_occupant_id`.

`[[presence_triggers]]`: `id`, `jid`, `event` (`online`/`offline`), `prompt`,
`enabled`.

`[[room_presence_triggers]]`: `id`, `room_jid`, `event="join"`, `nick`/`jid`,
`min_affiliation`, `recurrence` (`once`/`daily`/`weekly`), окно
(`start_at`/`end_at` или `window_start`/`window_end`/`weekdays`), `timezone`,
`prompt`, `enabled`.

### `[webhooks]`, `[[webhooks.routes]]`

`[webhooks]`: `enabled`, `host`, `port`, `max_body_bytes`,
`rate_limit_per_minute`.
`[[webhooks.routes]]`: `id`, `secret`, `jid` или `room_jid`, `prompt`,
`enabled`. Требуется `deferred.enabled = true` для обработки.

### `[mcp]`, `[[mcp.servers]]`

`[mcp]`: `enabled`.
`[[mcp.servers]]`: `id`, `command`, `args`, `env`, `allowed_tools` (обязателен),
`max_output_chars`, `timeout_seconds`. Только stdio; tools из allowlist
регистрируются как `mcp_<server>_<tool>`.

### `[pubsub]`, `[pubsub.pep]`

`[[pubsub.subscriptions]]`: `id`, `service`, `node`, `jid` или `room_jid`,
`prompt`, `enabled`.
`[pubsub.pep]`: `enabled`, `allowed_jids`, `event_types`
(`mood`/`activity`/`tune`/`location`), `jid` или `room_jid`, `prompt`.
Требуется `deferred.enabled = true`.

### Переменные окружения

| Переменная | Назначение |
| --- | --- |
| `XMPP_JID`, `XMPP_PASSWORD` | C2S |
| `XMPP_COMPONENT_SECRET` | Component |
| `ALLOWED_JIDS`, `ALLOWED_DOMAINS` | Allowlists |
| `ADMIN_JIDS` | Ботадмины |
| `LLM_API_KEY`, `LLM_BASE_URL` | Основной LLM-провайдер |
| `OPENAI_API_KEY`, `ANTHROPIC_API_KEY` | Tier другого провайдера |
| `TAVILY_API_KEY`, `GITHUB_TOKEN` | Skills |
| `FRONT_API_KEY`, `JIRA_AUTHORIZATION` | Примеры REST credentials |
| `WEBHOOK_*` | Секреты webhook-роутов |

### State-файлы

| Путь | Что |
| --- | --- |
| `data/state/rooms.json` | runtime-комнаты |
| `data/state/room_settings.json` | runtime-настройки комнат (override только whitelisted-полей) |
| `data/state/room_presence.json` | occupancy комнат для missed-reminder и триггеров |
| `data/state/room_presence_triggers.json` | динамические room-presence триггеры |
| `data/state/room_trigger_state.json` | состояние срабатывания room-триггеров |
| `data/state/room_permissions.json` | runtime-overrides прав комнат |
| `data/state/ttrss_accounts.json` | TTRSS-подключения (0600, секреты) |
| `data/state/ttrss_watches.json` | TTRSS watches/состояние polling |
| `data/state/nextcloud_accounts.json` | Nextcloud-подключения (0600, секреты) |
| `data/state/nextcloud_reminder_state.json` | Nextcloud reminder dedupe/state и target доставки |
| `data/state/nextcloud_access.json` | уровни доступа Nextcloud, Hats-правила и публичный флаг комнат |
| `data/state/email_accounts.json` | почтовые аккаунты и app passwords (0600) |
| `data/state/email_access.json` | уровни доступа почты, Hats-правила и публичный флаг комнат |
| `data/state/email_watches.json` | наблюдения за новыми письмами и их курсоры |
| `data/state/email_tracking.json` | отслеживание ответов на отправленные письма |
| `data/state/mam_state.json` | курсоры MAM, bootstrap и ошибки синхронизации |
| `data/memory/<scope>/archive.jsonl` | локальный архив переписки (`filesystem` backend) |
| `data/state/missed_reminders.json` | очередь missed-уведомлений |
| `data/state/skills.json` | выключенные skills |
| `data/state/agent.db` | sessions, memory, usage, scheduler, dynamic tasks и deferred при `backend="sqlite"` |
| `data/state/usage.db` | токены/стоимость только для filesystem-режима |
| `data/state/scheduler.json` | next/last run только для filesystem-режима |
| `data/state/dynamic_tasks.json` | задачи из чата только для filesystem-режима |
| `data/state/presence.json` | последнее presence |
| `data/state/deferred.json` | очередь отложенной доставки только для filesystem-режима |
| `data/state/ignored.json` | ignore-list |
| `logs/agent.log`, `.1` | текущая/предыдущая сессия лога |

## Диагностика ошибок

Пользователю в XMPP уходит короткое локализованное сообщение без внутренних
hostname/IP, HTTP-тел и traceback. Технические детали остаются в
`logs/agent.log`; полный traceback — только при `[logging] level = "DEBUG"`.

| Сообщение/категория | Что проверить |
| --- | --- |
| LLM provider is unreachable | `[llm].base_url`, DNS (`getent hosts`), `curl http://host:11434/api/tags`, firewall |
| LLM provider did not respond in time | сеть/провайдер, `[llm].request_timeout` |
| LLM provider rejected credentials | API key/токен провайдера, выбранный tier |
| LLM provider rate limit | лимиты провайдера; подождать/снизить частоту |
| LLM provider returned an error | статус/доступность провайдера |
| LLM provider returned an invalid response | совместимость API, формат ответа |
| XMPP transport error | соединение с XMPP-сервером |
| Token quota exceeded | `[quotas]`, `/usage`, `/cost` |
| Internal/unexpected error | `logs/agent.log`, DEBUG-уровень |

### Что писать в лог

- Ожидаемые LLM-ошибки (DNS, timeout, 401, 429, 5xx, bad response) — одна
  строка `WARNING` с категорией и безопасным endpoint; traceback только при
  DEBUG.
- Неожиданные исключения — `ERROR` + traceback.
- `httpcore` приглушён до WARNING, `httpx` — до INFO, чтобы DEBUG-уровень
  приложения не тонул в сетевом шуме.
- `Authentication failed: not-authorized` от Slixmpp — это внутренний SASL
  fallback; если сессия после этого поднялась, это не фатальная ошибка.

Пример для Ollama с неверным hostname:

```text
WARNING agent.runtime.runtime: LLM connection failed for alice@example.com:
ollama request to http://microllama:11434/api/chat failed: ...
```

В чат при этом уйдёт:

```text
The LLM provider is unreachable. Check the network and the configured base URL.
```

## Эксплуатация

State-файлы:

| Путь | Что |
| --- | --- |
| `data/state/rooms.json` | runtime-комнаты |
| `data/state/room_settings.json` | runtime-настройки комнат (override только whitelisted-полей) |
| `data/state/room_presence.json` | occupancy комнат для missed-reminder и триггеров |
| `data/state/room_presence_triggers.json` | динамические room-presence триггеры |
| `data/state/room_trigger_state.json` | состояние срабатывания room-триггеров |
| `data/state/room_permissions.json` | runtime-overrides прав комнат |
| `data/state/ttrss_accounts.json` | TTRSS-подключения (0600, секреты) |
| `data/state/ttrss_watches.json` | TTRSS watches/состояние polling |
| `data/state/nextcloud_accounts.json` | Nextcloud-подключения (0600, секреты) |
| `data/state/nextcloud_reminder_state.json` | Nextcloud reminder dedupe/state и target доставки |
| `data/state/nextcloud_access.json` | уровни доступа Nextcloud, Hats-правила и публичный флаг комнат |
| `data/state/email_accounts.json` | почтовые аккаунты и app passwords (0600) |
| `data/state/email_access.json` | уровни доступа почты, Hats-правила и публичный флаг комнат |
| `data/state/email_watches.json` | наблюдения за новыми письмами и их курсоры |
| `data/state/email_tracking.json` | отслеживание ответов на отправленные письма |
| `data/state/mam_state.json` | курсоры MAM, bootstrap и ошибки синхронизации |
| `data/memory/<scope>/archive.jsonl` | локальный архив переписки (`filesystem` backend) |
| `data/state/missed_reminders.json` | очередь missed-уведомлений |
| `data/state/skills.json` | выключенные skills |
| `data/state/agent.db` | sessions, memory, usage, scheduler, dynamic tasks и deferred при `backend="sqlite"` |
| `data/state/usage.db` | токены/стоимость только для filesystem-режима |
| `data/state/scheduler.json` | next/last run задач только для filesystem-режима |
| `data/state/presence.json` | последнее presence |
| `data/state/deferred.json` | очередь отложенной доставки только для filesystem-режима |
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

### systemd

Готовый unit лежит в корне проекта: `aixmppbot.service`.

- `User=`/`Group=` — `aixmppbot`;
- `WorkingDirectory=/service/aixmppbot/AIXmppBot`;
- `ExecStart` — venv-интерпретатор + `python -m agent --config ...`;
- `MemoryMax=300M`, `MemoryHigh=270M`, `MemorySwapMax=0`;
- `Restart=on-failure`, но код выхода 2 (ошибка конфига) не вызывает restart.

```bash
sudo install -m 0644 aixmppbot.service /etc/systemd/system/aixmppbot.service
sudo systemctl daemon-reload
sudo systemctl enable --now aixmppbot
systemctl show aixmppbot -p MemoryMax -p MemoryCurrent
journalctl -u aixmppbot -f
```

Приложение само читает `.env` из рабочего каталога; `EnvironmentFile` не нужен.
Каталоги `data/` и `logs/` должны быть доступны на запись пользователю
`aixmppbot`. Если MCP-серверам нужен доступ к домашним каталогам, ослабьте
`Protect*`-опции (сейчас `ProtectHome` намеренно не включён).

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
- **Phase 6**: XEP-0198/0280, MariaDB backend (optional future), distributed
  scheduler, systemd, health/metrics.
- **Phase 7**: Wasm sandbox; generated skills остаются declarative до него.

## Как обновлять этот документ

1. При реализации фичи обновите её раздел и статус-матрицу.
2. Укажите конфиг, команды/tools, ограничения и тесты.
3. Обновите дату «Последнее обновление».
4. Изменения в Guide входят в тот же коммит, что и код фичи.
