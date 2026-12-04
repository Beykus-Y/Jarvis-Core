# Jarvis Core

Исполнительный слой Jarvis Core для запуска разрешённых локальных агентов по
запросу внешнего оркестратора Джарвис (ChatGPT Dots). Решения о выборе модели,
распределении задач, повторных попытках и качестве принимает оркестратор; Jarvis
Core отвечает за изоляцию, запуск процессов, ресурсы, результаты, метрики и
нативные MCP Events. Текущая версия — **0.2**: OpenCode CLI, независимый
control supervisor + отдельный executor worker под `jarvis-exec`, OAuth 2.1,
публичный HTTPS endpoint за reverse proxy и готовые конфигурации для ручного
развёртывания.

## Что уже работает

Инструменты MCP:

| Инструмент | Назначение | Scope |
| --- | --- | --- |
| `ping` | Проверка доступности сервера | `jarvis.read` |
| `get_server_info` | Версия, протоколы, возможности, счётчики | `jarvis.read` |
| `register_test_task` | Безопасная задача-имитация с задержкой 0.1–60 с | `jarvis.write` |
| `get_task_status` | Состояние задачи и факт отправки события | `jarvis.read` |
| `get_task_result` | Результат завершённой задачи | `jarvis.read` |
| `get_task_event_delivery` | Терминальное событие и доставки собственных подписок | `jarvis.read` |
| `list_agent_executors` | Доступные исполнители и версия CLI | `jarvis.read` |
| `list_agent_models` | Разрешённые provider/model | `jarvis.read` |
| `start_agent_task` | Асинхронный запуск реального агента | `jarvis.write` |
| `get_agent_task_status` | Статус, heartbeat, стабильные ID | `jarvis.read` |
| `get_agent_task_result` | Результат и метрики | `jarvis.read` |
| `get_agent_task_log` | Ограниченный фрагмент stdout/stderr | `jarvis.read` |
| `cancel_agent_task` | Отмена дерева процессов | `jarvis.write` |
| `list_active_agent_tasks` | Очередь и активные задачи | `jarvis.read` |
| `get_agent_limits` | Ресурсы, concurrency, лимиты провайдеров | `jarvis.read` |
| `get_quota_status` | Нормализованные квоты Codex/OpenCode | `jarvis.read` |
| `refresh_quota` | Управляемый force refresh без сброса квоты | `jarvis.write` |
| `get_quota_history` | Ограниченная история снимков | `jarvis.read` |
| `capture_quota_snapshot` | Before/after снимок для Cloud-запуска | `jarvis.write` |

MCP Events:

- `events/list` — каталог `task.completed`, `task.started`, `task.failed`,
  `task.cancelled`, `task.interrupted`, `quota.snapshot`;
- `events/subscribe` — постоянная подписка с TTL и проверкой callback URL;
- `events/unsubscribe` — идемпотентная отписка;
- подписанные webhook-доставки по Standard Webhooks;
- серверная фильтрация по аргументам подписки;
- read-only диагностика терминального события и доставок собственных подписок;
- защита от SSRF, повторной постановки события и потери при перезапуске;
- SQLite-хранилище задач, подписок, событий, доставок, OAuth-клиентов,
  токенов и метрик;
- восстановление незавершённых задач, outbox-событий и доставок после рестарта;
- `ExecutorAdapter`/`ExecutorRegistry` для безопасной симуляции и отдельный
  `OpenCodeAdapter` с несколькими разрешёнными provider/model;
- независимый control supervisor: MCP только ставит задачу в SQLite, а
  исполнитель работает отдельным процессом под UID `jarvis-exec`;
- агент не имеет доступа к SQLite, `secrets.key`, control env и OAuth-данным
  control-слоя; worker получает только task spec/worktree/свои credentials;
- изолированные git worktree, heartbeat, timeout, отмена дерева процессов,
  сохранение stdout/stderr и восстановление после падения control supervisor;
- общий бюджет **system** `jarvisworkers.slice`: 2 CPU / 2 GiB для всех
  system-исполнителей, без отдельного лимита на агента; user-слайс с тем же
  именем — другая cgroup и не разделяет бюджет;
- структурированные технические метрики запуска через MCP (токены, стоимость,
  CPU/RAM peak, диск, exit code, stop reason, стабильные task/run/session ID).

Протокол и авторизация:

- MCP 2.0, `protocolVersion = 2026-07-28` (`server/discover`, per-request `_meta`);
- Streamable HTTP, JSON-ответы, endpoint `/mcp`;
- legacy `initialize` (2024-11-05 … 2025-11-25) поддерживается тем же сервером;
- capability `events` добавлен в оба вида discovery-ответов;
- OAuth 2.1 Authorization Code + PKCE S256, Dynamic Client Registration;
- OAuth discovery: RFC 9728 protected-resource metadata и RFC 8414
  authorization-server metadata;
- scopes `jarvis.read` / `jarvis.write`, проверка на каждом инструменте и
  событийном методе;
- owner-пароль хранится только как scrypt-хеш; access/refresh токены — только
  как SHA-256 хеши; webhook-секреты — AES-256-GCM.

## Требования

- Linux, Python 3.10+.
- Локальное виртуальное окружение проекта.
- Никаких системных пакетов, sudo или изменения системных конфигураций агентом.

В этом окружении у системного Python не было `ensurepip`, поэтому venv был
создан без pip и pip установлен внутрь venv. Обычный путь:

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
```

Если `ensurepip` недоступен:

```bash
python3 -m venv --without-pip .venv
curl -fsSL https://bootstrap.pypa.io/get-pip.py -o /tmp/get-pip.py
.venv/bin/python /tmp/get-pip.py
.venv/bin/pip install -e '.[dev]'
```

## Локальный запуск

```bash
# из корня репозитория
.venv/bin/jarvis-core serve --data-dir ./.jarvis-data
```

Сервер слушает только `127.0.0.1:8765`:

```text
http://127.0.0.1:8765/mcp
```

SQLite и ключ шифрования webhook-секретов создаются в `./.jarvis-data`.
Каталог и файлы закрываются правами `0700/0600`.

Другие команды:

```bash
.venv/bin/jarvis-core init-db --data-dir ./.jarvis-data
.venv/bin/jarvis-core info --data-dir ./.jarvis-data
.venv/bin/jarvis-core hash-password
```

## Production-профиль

Публичный домен: `https://jarvis.beykus.fun`.
Публичный MCP endpoint: `https://jarvis.beykus.fun/mcp`.
Локальный bind: `127.0.0.1:8765`; TLS и публикация — только через Nginx.
MCP-сервис и control supervisor работают под `jarvis-core`; OpenCode
исполняется отдельным worker-сервисом под `jarvis-exec`, который не имеет
доступа к `/var/lib/jarvis-core`, `secrets.key` и control env. OpenCode
устанавливается и авторизуется только под `jarvis-exec` в его HOME.

Production-конфигурация:

```bash
export JARVIS_DATA_DIR=/var/lib/jarvis-core
export JARVIS_PUBLIC_BASE_URL=https://jarvis.beykus.fun
export JARVIS_AUTH_MODE=oauth
export JARVIS_OAUTH_SUBJECT=owner
export JARVIS_TRUST_PROXY_HEADERS=1
export JARVIS_OAUTH_PASSWORD_HASH='scrypt$...'
export JARVIS_PROJECTS_ROOT=/var/lib/jarvis-core/projects
export JARVIS_OPENCODE_BIN=/opt/opencode/bin/opencode
export JARVIS_OPENCODE_ALLOWED_MODELS=opencode/deepseek-v4.1-flash-free
export JARVIS_AGENT_MAX_CONCURRENCY=1
export JARVIS_AGENT_CPU_LIMIT=2
export JARVIS_AGENT_MEMORY_LIMIT_MB=2048

.venv/bin/jarvis-core serve --host 127.0.0.1 --port 8765
# отдельный процесс/сервис:
.venv/bin/jarvis-core supervisor --data-dir /var/lib/jarvis-core
# отдельный executor-процесс/сервис:
.venv/bin/jarvis-core agent-worker --worker-root /var/lib/jarvis-worker
```

`JARVIS_OAUTH_PASSWORD_HASH` генерируется командой `jarvis-core hash-password`.
Хеш содержит `$`, поэтому в systemd EnvironmentFile его нужно заключать в
одинарные кавычки. Пароль в открытом виде нигде не хранится.

Публичный hostname без OAuth отклоняется на старте. HTTP вне loopback также
отклоняется. Это защищает от случайного выставления unauthenticated endpoint.

### OAuth discovery

```bash
curl -s https://jarvis.beykus.fun/.well-known/oauth-protected-resource | jq
curl -s https://jarvis.beykus.fun/.well-known/oauth-protected-resource/mcp | jq
curl -s https://jarvis.beykus.fun/.well-known/oauth-authorization-server | jq
```

Ожидается:

- `resource = https://jarvis.beykus.fun/mcp`;
- `authorization_servers = ["https://jarvis.beykus.fun/"]`;
- scopes `jarvis.read`, `jarvis.write`;
- endpoints `/authorize`, `/token`, `/register`, `/revoke`;
- PKCE `S256`, public clients `none`, DCR;
- `authorization_response_iss_parameter_supported = true`;
- per-tool `securitySchemes` (`oauth2` + scopes) в tool metadata.

Issuer в метаданных канонизируется SDK с завершающим `/`; параметр `iss` в
authorization response совпадает с этим значением.

Поток:

1. MCP-клиент получает `401` с `WWW-Authenticate` и resource metadata URL.
2. Регистрируется через `/register` (DCR) или использует предрегистрацию.
3. Открывает `/authorize` с PKCE S256.
4. Владелец вводит пароль на `/oauth/login`.
5. Клиент меняет `code` на access/refresh token в `/token`.
6. Токен передаётся как `Authorization: Bearer ...` на `/mcp`.
7. Read-only токен не может вызвать write-инструменты и `events/subscribe`.

### Готовые конфигурации

- [deploy/nginx/jarvis.beykus.fun.conf.example](deploy/nginx/jarvis.beykus.fun.conf.example)
- [deploy/systemd/jarvis-core.service.example](deploy/systemd/jarvis-core.service.example)
- [deploy/systemd/jarvis-core-supervisor.service.example](deploy/systemd/jarvis-core-supervisor.service.example)
- [deploy/systemd/jarvis-core-worker.service.example](deploy/systemd/jarvis-core-worker.service.example)
- [deploy/systemd/jarvisworkers.slice.example](deploy/systemd/jarvisworkers.slice.example)
- [deploy/systemd/jarvis-core.env.example](deploy/systemd/jarvis-core.env.example)
- [deploy/systemd/jarvis-worker.env.example](deploy/systemd/jarvis-worker.env.example)
- [deploy/README.md](deploy/README.md) — пошаговое ручное развёртывание
- [deploy/UPGRADE-0.2.md](deploy/UPGRADE-0.2.md) — backup/rollback и порядок обновления

Агент **не устанавливает** эти файлы. Nginx, systemd, firewall и права
пользователей меняются только вручную администратором.

## Переменные окружения

| Переменная | Значение |
| --- | --- |
| `JARVIS_DATA_DIR` | Каталог состояния (по умолчанию `~/.local/share/jarvis-core`) |
| `JARVIS_DB_PATH` | Явный путь к SQLite |
| `JARVIS_PUBLIC_BASE_URL` | Публичный origin, например `https://jarvis.beykus.fun` |
| `JARVIS_AUTH_MODE` | `none` для loopback-разработки или `oauth` |
| `JARVIS_OAUTH_PASSWORD_HASH` | scrypt-хеш owner-пароля |
| `JARVIS_OAUTH_SUBJECT` | Идентификатор владельца в токенах (по умолчанию `owner`) |
| `JARVIS_TRUST_PROXY_HEADERS` | Доверять `X-Forwarded-For` от локального прокси |
| `JARVIS_ALLOW_LOOPBACK_HTTP_WEBHOOKS` | Dev-only HTTP callbacks на loopback |
| `JARVIS_LOG_LEVEL` | `DEBUG`/`INFO`/`WARNING`/`ERROR` |

`JARVIS_HOST` принимается только `127.0.0.1`. Порт задаётся `--port` или
`JARVIS_PORT`.

## Проверка протокола вручную

MCP 2.0 discovery (без токена в OAuth-режиме вернёт 401 — это ожидаемо):

```bash
curl -i https://jarvis.beykus.fun/mcp \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json' \
  -H 'Mcp-Protocol-Version: 2026-07-28' \
  -H 'Mcp-Method: server/discover' \
  -d '{
    "jsonrpc":"2.0",
    "id":1,
    "method":"server/discover",
    "params":{
      "_meta":{
        "io.modelcontextprotocol/protocolVersion":"2026-07-28",
        "io.modelcontextprotocol/clientCapabilities":{}
      }
    }
  }'
```

В ответе с Bearer-токеном должно быть `"capabilities":{"events":{},...}` и
`"supportedVersions":["2026-07-28"]`.

Для MCP Inspector выберите Streamable HTTP и укажите публичный или локальный
endpoint. Inspector поддерживает OAuth-поток; для локального режима без OAuth
токен не нужен.

## Локальный webhook для разработки

По умолчанию callback URL обязан быть публичным HTTPS. Для локального теста
можно явно разрешить HTTP только на loopback:

```bash
.venv/bin/jarvis-core serve \
  --data-dir ./.jarvis-data \
  --allow-loopback-http-webhooks
```

Этот флаг не предназначен для production. Подпись, challenge и SSRF-проверки
при этом продолжают работать.

Пример подписки (в OAuth-режиме добавьте `Authorization: Bearer ...`):

```bash
SECRET="whsec_$(openssl rand -base64 32 | tr -d '\n')"

curl -s http://127.0.0.1:8765/mcp \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json' \
  -H 'Mcp-Protocol-Version: 2026-07-28' \
  -H 'Mcp-Method: events/subscribe' \
  -d "{
    \"jsonrpc\":\"2.0\",
    \"id\":10,
    \"method\":\"events/subscribe\",
    \"params\":{
      \"name\":\"task.completed\",
      \"arguments\":{},
      \"delivery\":{
        \"mode\":\"webhook\",
        \"url\":\"http://127.0.0.1:9000/hook\",
        \"secret\":\"$SECRET\"
      },
      \"ttlMs\":60000,
      \"_meta\":{
        \"io.modelcontextprotocol/protocolVersion\":\"2026-07-28\",
        \"io.modelcontextprotocol/clientCapabilities\":{}
      }
    }
  }"
```

Callback-приёмник должен ответить на проверочный POST:

```json
{"challenge": "<значение из запроса>"}
```

и проверять Standard Webhooks-подпись:

```text
HMAC-SHA256(
  key = base64decode(secret без "whsec_"),
  message = webhook-id + "." + webhook-timestamp + "." + raw_body
)
```

Подробности — в [docs/mcp-events.md](docs/mcp-events.md).

## Тесты

```bash
.venv/bin/ruff check src tests
.venv/bin/ruff format --check src tests
.venv/bin/pytest -q
```

Текущий результат (2026-12-04):

```text
68 passed in 37s
ruff: All checks passed!
```

Тесты поднимают настоящий Streamable HTTP сервер на `127.0.0.1`, настоящий
HTTP callback-приёмник, проверяют подписи, оба протокольных поколения,
фильтрацию, повторные доставки, восстановление после перезапуска и полный
OAuth 2.1 flow: discovery, DCR, PKCE, owner login, token exchange, refresh,
revocation, scope enforcement. Отдельный тест проходит весь flow штатным
OAuth-клиентом MCP SDK.

## Безопасность

- Bind только `127.0.0.1`; публикация — через Nginx с TLS.
- Публичный hostname требует OAuth; обходного режима нет.
- Нет инструментов Bash, shell, файлового доступа или запуска кода.
- OAuth 2.1 Authorization Code + PKCE S256, DCR, refresh rotation.
- Owner-пароль — scrypt; токены — SHA-256 hashes; webhook-секреты —
  AES-256-GCM.
- Per-tool scopes: read-only токены не могут создавать задачи и подписки.
- Webhook callback: только HTTPS; HTTP разрешён лишь явным dev-флагом и только
  для loopback.
- SSRF-защита: DNS резолвится перед каждой попыткой, все адреса обязаны быть
  публичными, соединение пинится на проверенный IP, TLS-проверка сохраняет
  исходный hostname, редиректы запрещены.
- Событие и строки доставки создаются в одной транзакции; повторное завершение
  задачи не создаёт дубль.
- Секреты не попадают в ответы инструментов и логи.
- Nginx и systemd примеры добавляют rate limits, HSTS и sandboxing.

Полная модель угроз: [docs/security.md](docs/security.md).

## Ограничения

- Один owner-аккаунт (`JARVIS_OAUTH_SUBJECT`). Multi-tenant OAuth появится
  позже; DCR открыт, но авторизация требует owner-пароль.
- Нет разграничения задач по owner в таблицах `tasks`/`agent_tasks`; в текущем
  профиле владелец один.
- Worktree и артефакты задач сохраняются для разбора; автоматическая очистка
  старых worktree/логов — задача следующего этапа.
- MCP и control supervisor используют одну SQLite-базу и один UID; worker —
  отдельный UID с файловым spool. Несколько независимых control-реплик пока не
  поддерживаются.
- Worker и control используют system `jarvisworkers.slice`; нельзя добавлять
  второй независимый бюджет 2 CPU / 2 GiB. Старый user-manager executor
  останавливается до запуска system worker.
- Webhook-доставка at-least-once: при аварии между отправкой и подтверждением
  возможна повторная отправка с тем же `eventId`; получатель дедуплицирует по
  `webhook-id`/`eventId`.
- Supervisor не повторяет задачу автоматически, если исход неизвестен; такая
  задача помечается `interrupted`.
- Лимиты провайдеров не объединяются. OpenCode 2.4.4 отдаёт
  `api --standalone GET /api/experimental/usage/limits`; worker сохраняет
  raw-ответы до/после задачи, отсутствующие поля остаются unknown. Отдельный
  quota manager нормализует Codex/OpenCode и описан в
  [docs/quota-manager.md](docs/quota-manager.md).
- Cache read/write токены сохраняются раздельно; JSONL парсится потоково по
  всему файлу, ограничивается только текст summary.
- Нет replay/cursor-истории для подписок: `cursor` всегда `null`.
- Нет polling/streaming режимов MCP Events — только webhook.
- В 0.2 включён только OpenCode executor; Codex/Antigravity/Alibaba остаются
  будущими executor-адаптерами. Codex quota collector — только read-only
  измерение лимитов, не запуск задач. `register_test_task` по-прежнему
  безопасная имитация.
- Google Sheets/Google API не входят в Jarvis Core: журнал и аналитика
  принадлежат оркестратору Джарвис (Dots).
- Rate limiter логина хранится в памяти и сбрасывается при рестарте; Nginx
  rate limit остаётся вторым рубежом.
- Legacy-сессии живут в памяти процесса; MCP 2.0 stateless, но SQLite-состояние
  привязано к одному экземпляру.
- `/revoke` в SDK требует поле `client_secret` даже для public client; клиенты,
  которые его опускают, получат 400. Access/refresh tokens всё равно истекают.

## Дальнейший план

Кратко; подробно — [docs/roadmap.md](docs/roadmap.md).

1. **0.2 — выполнено.** OpenCode CLI, control supervisor + отдельный
   executor worker под `jarvis-exec`, реальные MCP инструменты,
   lifecycle-события, worktree-изоляция, общий ресурсный бюджет.
2. **0.3 — дополнительные исполнители и операции.** Codex CLI, официальный
   Antigravity interface, Alibaba Model Studio API; аудит, multi-tenant,
   очистка старых worktree/артефактов.
3. **0.4 — наблюдаемость и надёжность.** Prometheus/OTel, structured logs,
   replay курсоров, dead-letter, несколько supervisor-реплик с lease.
4. **0.5 — production-операции.** Бэкапы, ротация ключей, алерты, нагрузочные
   тесты, multi-replica.

## Лицензия

MIT. См. [LICENSE](LICENSE).