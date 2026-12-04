# Архитектура Jarvis Core

## 1. Контекст

Jarvis Core — исполнительный слой для локального запуска разрешённых агентов
по запросу внешнего оркестратора Джарвис (ChatGPT Dots). Оркестратор принимает
решения о моделях, распределении задач, повторах, качестве и глобальном журнале.
Jarvis Core не является самостоятельным оркестратором и не интегрируется с
Google Sheets/Google API.

На текущем этапе реализованы:

- безопасная имитация задач и реальный OpenCode CLI;
- независимый supervisor процессов;
- MCP Events с webhook-доставкой;
- OAuth 2.1 resource/authorization server;
- production-профиль за TLS reverse proxy;
- постоянное состояние в SQLite и восстановление после перезапуска.

Сервер никогда не запускает модели, shell, произвольный код и не читает
пользовательские файлы. `register_test_task` только создаёт запись в SQLite и
будит внутренний scheduler.

## 2. Компоненты

```text
                         Internet / ChatGPT Dots
                                   |
                          HTTPS (Nginx, TLS)
                                   |
                    127.0.0.1:8765 (loopback only)
                                   |
                 +-----------------+------------------+
                 |                                    |
      OAuth discovery / login                 /mcp Streamable HTTP
      /authorize /token /register             + MCP 2026-07-28
      /revoke /.well-known/*                  + legacy initialize
                 |                                    |
                 +-----------------+------------------+
                                   |
                           MCPServer (SDK 2.3.0)
                                   |
       +------------+------------+------------+-------------+
       |            |            |            |             |
    tools        events/*     ASGI shim     OAuth        lifespan
    server.py    handlers     capabilities  provider     runtime.py
       |            |            |            |             |
       +------------+------------+------------+-------------+
                                   |
                              SQLite (WAL)
                                   |
              tasks / subscriptions / outbox / deliveries
              oauth clients / codes / access & refresh tokens
              metrics / callback verifications
                                   |
                         Event delivery worker
                                   |
                         HTTPS webhook (Standard Webhooks)
```

### `app.py`

Собирает `MCPServer`, OAuth settings, login route, ASGI middleware и
`streamable_http_app(json_response=True)`. Задаёт:

- `/mcp` endpoint;
- DNS-rebinding protection: разрешены только `127.0.0.1`, `localhost` и
  публичный hostname;
- OAuth discovery и login;
- `EventsCapabilityMiddleware` для `capabilities.events`;
- `OAuthDiscoveryMiddleware` для корректных scope/token metadata.

### `server.py`

Регистрирует пять MCP-инструментов и три custom JSON-RPC метода:

```text
tools/list, tools/call
events/list, events/subscribe, events/unsubscribe
```

Проверяет scopes:

- `jarvis.read` — глобально требуется для `/mcp`;
- `jarvis.write` — дополнительно требуется для `register_test_task`,
  `events/subscribe`, `events/unsubscribe`.

Principal берётся из OAuth subject (`owner`) или `local`, если auth выключен.
Этот principal входит в ключ подписки.

### `runtime.py`

Владеет жизненным циклом:

1. открыть SQLite и применить миграции;
2. загрузить/создать ключ шифрования;
3. очистить истёкшие OAuth-записи;
4. восстановить delivering → pending;
5. деактивировать истёкшие подписки;
6. запустить delivery worker;
7. возобновить scheduled tasks и outbox-события;
8. при остановке сначала отменить задачи, затем worker, затем закрыть БД.

### `db.py`

Одна SQLite-база в WAL-режиме. Схема версионируется через
`PRAGMA user_version`:

- v1 — tasks, subscriptions, events, deliveries, metrics;
- v2/v3 — OAuth clients, pending authorizations, codes, access/refresh tokens,
  grant linkage для отзыва access+refresh одной сессией;
- v4 — agent_tasks, agent_executor_state, task/run/session IDs, metrics,
  heartbeat, stop reason и terminal-event flags;
- v5 — base_ref/base_sha для задачи и привязка worktree к проверенной базе;
- v6 — нормализованные quota_snapshots и quota_collector_state.

Транзакции пишутся через `BEGIN IMMEDIATE`; MCP и supervisor — два процесса,
которые сериализуют запись через SQLite. Это
осознанное ограничение: горизонтальное масштабирование потребует общего
хранилища и lease для доставки.

### `executors/`

Явный контракт `ExecutorAdapter` и `ExecutorRegistry`:

- `name` и `ExecutorCapabilities`;
- `execute(ExecutionRequest) -> ExecutionResult`;
- обязательные флаги `real_ai_models`, `arbitrary_shell`,
  `arbitrary_file_access`, `outbound_network`;
- без fallback-провайдера: неизвестный adapter — ошибка;
- simulation mode принимает только `SimulatedTestExecutor`;
- TaskService отвергает adapter с небезопасными capabilities.

Реальные адаптеры (OpenCode Free/Go, Antigravity CLI, Alibaba) будут
реализовывать этот интерфейс после security review и проверки условий
использования.

### `agents/`

Исполнительный слой отделён от MCP:

- `repository.py` — очередь и постоянное состояние `agent_tasks`;
- `supervisor.py` — control process: claim, worktree, task spec, heartbeat,
  timeout/cancel files, recovery, metrics, terminal events; it never spawns
  OpenCode in isolated mode;
- `worker.py` — separate-UID executor service: spec pickup, OpenCode spawn,
  timeout/cancel/process-tree kill, JSONL/session metrics, status spool;
- `worker_protocol.py` — filesystem-only control/worker protocol (no DB/secrets);
- `opencode.py` — OpenCode v2.4.4 adapter (JSONL, session ID, token/cost);
- `worktrees.py` — контролируемый `git worktree add` по allowlisted project;
- `resources.py` — affinity, RSS/CPU sampling, process-tree helpers;
- `publisher.py` — идемпотентные `task.started`/terminal events в outbox;
- `tools.py` — MCP control-plane tools.

MCP только вставляет `queued` задачу в SQLite. Supervisor работает отдельным
systemd-процессом и не зависит от HTTP-запроса, Dots или MCP-сервиса.

```text
Dots -> MCP start_agent_task -> SQLite queued
                                  |
                    control supervisor (jarvis-core)
                    worktree + launch.json, no OpenCode
                                  |
                    worker spool (jarvis-worker, 2770)
                                  |
                    worker (jarvis-exec, no DB/secrets)
                    OpenCode + own credentials/HOME
                                  |
                    stdout/stderr/session.json + status.json
                                  |
                    control supervisor -> EventService outbox -> webhook
```

Resource budget: system `jarvisworkers.slice` — один общий `MemoryMax=2G`,
`CPUQuota=200%` для system-исполнителей; начальная concurrency 1. Слайс с тем
же именем в user-менеджере `jarvis` — другая cgroup и не разделяет бюджет;
старый user-executor останавливается до запуска system worker.
Задачи не получают отдельный лимит 2 CPU/2 GiB. MCP/supervisor работают под
`jarvis-core`; worker — под `jarvis-exec` с группой `jarvis-worker`.
Control data (`/var/lib/jarvis-core`, 0700) недоступен worker UID.

### `quotas/`

Нормализованный слой лимитов Codex/OpenCode: contract, adapter API, Codex
stdio JSON-RPC collector, OpenCode usage adapter, SQLite cache/history,
single-flight refresh и before/after снимки. Не запускает модели и не
сбрасывает квоты; подробнее — [quota-manager.md](quota-manager.md).

### `tasks.py`

Жизненный цикл тестовой задачи:

```text
scheduled --(delay)--> completed
```

Завершение и создание `task.completed` outbox-события выполняются в одной
транзакции. Флаг `event_emitted` защищает от повторной эмиссии. При старте:

- `scheduled` задачи снова ставятся в scheduler;
- просроченные завершаются;
- `completed` с `event_emitted=0` восстанавливают событие.

### `events.py`

Каталог событий, подписки, фильтрация, outbox и worker.

Ключ подписки:

```text
(principal, callback_url, event_name, canonical_json(arguments))
```

ID подписки детерминирован SHA-256 от этого ключа. Повторный subscribe с тем же
ключом обновляет TTL/секрет, а не создаёт дубль.

Событие и строки `webhook_deliveries` создаются атомарно. Уникальный индекс
`(event_id, subscription_id)` защищает от повторной постановки. Доставка:

```text
pending -> delivering -> delivered
                     -> pending (retry/backoff)
                     -> abandoned
                     -> cancelled
```

При рестарте `delivering` возвращается в `pending`; повторная отправка
использует тот же `eventId`, поэтому получатель может дедуплицировать.

### `webhooks.py`

- проверка схемы/URL/портов;
- DNS-резолвинг перед каждой попыткой;
- запрет private/loopback/link-local/reserved адресов (кроме явного dev-флага);
- пиннинг соединения на проверенный IP;
- сохранение TLS hostname verification;
- запрет redirects и proxy;
- Standard Webhooks HMAC-SHA256;
- лимит тела 256 KiB;
- таймауты и ограничение размера ответа.

### `secrets.py`

AES-256-GCM для webhook-секретов и JSON-записей OAuth-клиентов. Ключ:

- `JARVIS_DATA_DIR/secrets.key`, режим `0600`, каталог `0700`;
- либо может быть передан через будущий env-механизм;
- потеря ключа делает сохранённые секреты нечитаемыми.

### `auth.py`

OAuth 2.1 provider и owner login.

- DCR: client secret хранится зашифрованным, redirect URIs проверяются
  (HTTPS или loopback HTTP, без fragment).
- `/authorize`: SDK валидирует client/redirect/PKCE; provider создаёт pending
  authorization и возвращает URL login-страницы.
- `/oauth/login`: owner-пароль проверяется scrypt-хешем, после успеха создаётся
  одноразовый authorization code (в БД только SHA-256).
- `/token`: SDK проверяет client authentication, PKCE, redirect URI, expiry;
  provider выдаёт opaque access/refresh tokens (в БД только хеши).
- `/revoke`: отзывает access/refresh.
- Refresh rotation: старый refresh token становится недействительным.
- Access tokens привязаны к `resource = https://<host>/mcp`; bearer middleware
  отклоняет токены для другого resource.
- `iss` в authorization response совпадает с issuer metadata (SDK канонизирует
  issuer с завершающим `/`).

### `capabilities.py`

Два узких ASGI-шима:

1. `EventsCapabilityMiddleware` — добавляет `capabilities.events = {}` в ответы
   `initialize` и `server/discover`. SDK 2.3.0 не содержит этот draft-capability
   в типах, но поддерживает custom methods.
2. `OAuthDiscoveryMiddleware` — дополняет metadata:
   - protected-resource scopes: read + write;
   - authorization-server: public client `none`,
     `authorization_response_iss_parameter_supported`.

Никакого собственного JSON-RPC dispatcher нет: методы событий идут через
официальный SDK.

## 3. Протокол

### MCP 2.0 / 2026-07-28

- `server/discover` — capability discovery;
- каждый запрос несёт `_meta` с protocolVersion и clientCapabilities;
- HTTP routing headers: `Mcp-Protocol-Version`, `Mcp-Method` (и `Mcp-Name` для
  tool calls);
- нет session ID;
- ответы JSON, `resultType: complete` добавляет SDK.

### Legacy initialize

SDK параллельно обслуживает `2024-11-05 … 2025-11-25`:

- `initialize`;
- `notifications/initialized`;
- `Mcp-Session-Id`;
- те же tools и events методы.

### OAuth

- RFC 9728 protected resource metadata (root и path-specific `/mcp`);
- RFC 8414 authorization server metadata;
- per-tool `securitySchemes` metadata для ChatGPT;
- RFC 7591 dynamic client registration;
- RFC 7636 PKCE S256;
- RFC 8707 resource indicators;
- RFC 9207 issuer response parameter;
- RFC 7009 token revocation.

## 4. Reverse proxy

Nginx терминирует TLS на `jarvis.beykus.fun` и проксирует на loopback:

- `Host: jarvis.beykus.fun`;
- `X-Forwarded-Proto: https`;
- `X-Forwarded-For`;
- без buffering для SSE;
- длинные read timeouts;
- rate limits на OAuth endpoints;
- arbitrary paths → 404.

Приложение не доверяет `X-Forwarded-*` для построения URL: публичный origin
задан конфигурацией. `X-Forwarded-For` используется только для throttle логина,
и только если `JARVIS_TRUST_PROXY_HEADERS=1`.

## 5. Потоки данных

### Задача и событие

```text
MCP tools/call register_test_task
  -> TaskService: INSERT task (scheduled)
  -> asyncio sleeper
  -> complete_test_task:
       UPDATE task completed
       INSERT event_occurrences
       INSERT webhook_deliveries for matching subscriptions
       UPDATE task event_emitted=1
  -> EventService.wake()
  -> worker claims due delivery
  -> WebhookSender signs body
  -> POST callback
  -> delivered / retry / abandoned
```

### Подписка

```text
events/subscribe
  -> validate event + arguments schema
  -> validate whsec_ secret
  -> validate callback URL + DNS/SSRF policy
  -> signed verification challenge
  -> require 2xx + echoed challenge
  -> encrypt secret
  -> UPSERT subscription keyed by (principal,url,name,args)
  -> return deterministic id + refreshBefore
```

### OAuth

```text
401 WWW-Authenticate
  -> /.well-known/oauth-protected-resource/mcp
  -> /.well-known/oauth-authorization-server
  -> POST /register (DCR)
  -> GET /authorize (PKCE)
  -> GET/POST /oauth/login (owner password)
  -> 302 redirect_uri?code&state&iss
  -> POST /token (code + verifier)
  -> Bearer access token
  -> /mcp
```

## 6. Надёжность

- SQLite WAL + `BEGIN IMMEDIATE`;
- транзакционный outbox для событий;
- уникальные ограничения на доставки;
- retry с exponential backoff, максимум 5 попыток;
- 410/413/3xx не ретраятся;
- 408/425/429/5xx ретраятся;
- сетевые ошибки ретраятся;
- SSRF-нарушение — permanent abandon и деактивация подписки;
- scheduler и worker переживают рестарт;
- graceful shutdown с отменой задач.

## 7. Ограничения архитектуры

- MCP/supervisor и worker — разные UID и процессы; одна SQLite-база только у
  control-слоя. Worker не имеет доступа к БД/секретам;
- worker получает задания через файловый spool и пишет status/artifacts;
- горизонтальное масштабирование потребует общего хранилища и lease;
- один локальный owner и один allowlist проектов;
- OpenCode — единственный реальный адаптер 0.2; Codex/Antigravity/Alibaba —
  будущие адаптеры;
- глобальный журнал и Google Sheets принадлежат оркестратору Джарвис, не Jarvis Core;
- MCP и supervisor — два процесса на одну SQLite-базу; несколько независимых
  supervisor-реплик пока не поддерживаются;
- один owner principal;
- at-least-once webhook delivery;
- нет cursor replay;
- нет polling/streaming MCP Events;
- OAuth login — единственный человеческий фактор, пароль обязателен;
- DCR открыт, но авторизация требует owner-пароль;
- горизонтальное масштабирование, multi-tenant и executor-адаптеры — следующие
  этапы.