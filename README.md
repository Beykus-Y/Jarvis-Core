# Jarvis Core

Локальный MCP-сервер для оркестрации ИИ-агентов через ChatGPT Dots.
Текущая версия — **этап 0.1 + production-auth**: безопасная имитация задач,
MCP Events, OAuth 2.1, публичный HTTPS endpoint за reverse proxy и готовые
конфигурации для ручного развёртывания. Реальные ИИ-модели и произвольное
исполнение команд по-прежнему отсутствуют.

## Что уже работает

Инструменты MCP:

| Инструмент | Назначение | Scope |
| --- | --- | --- |
| `ping` | Проверка доступности сервера | `jarvis.read` |
| `get_server_info` | Версия, протоколы, возможности, счётчики | `jarvis.read` |
| `register_test_task` | Безопасная задача-имитация с задержкой 0.1–60 с | `jarvis.write` |
| `get_task_status` | Состояние задачи и факт отправки события | `jarvis.read` |
| `get_task_result` | Результат завершённой задачи | `jarvis.read` |

MCP Events:

- `events/list` — каталог событий (сейчас `task.completed`);
- `events/subscribe` — постоянная подписка с TTL и проверкой callback URL;
- `events/unsubscribe` — идемпотентная отписка;
- подписанные webhook-доставки по Standard Webhooks;
- серверная фильтрация по аргументам подписки;
- защита от SSRF, повторной постановки события и потери при перезапуске;
- SQLite-хранилище задач, подписок, событий, доставок, OAuth-клиентов,
  токенов и метрик;
- восстановление незавершённых задач, outbox-событий и доставок после рестарта;
- явный `ExecutorAdapter` + `ExecutorRegistry` (пока только безопасная
  симуляция; реальные провайдеры — следующий этап).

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

Production-конфигурация:

```bash
export JARVIS_DATA_DIR=/var/lib/jarvis-core
export JARVIS_PUBLIC_BASE_URL=https://jarvis.beykus.fun
export JARVIS_AUTH_MODE=oauth
export JARVIS_OAUTH_SUBJECT=owner
export JARVIS_TRUST_PROXY_HEADERS=1
export JARVIS_OAUTH_PASSWORD_HASH='scrypt$...'

.venv/bin/jarvis-core serve --host 127.0.0.1 --port 8765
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
- [deploy/systemd/jarvis-core.env.example](deploy/systemd/jarvis-core.env.example)
- [deploy/README.md](deploy/README.md) — пошаговое ручное развёртывание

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
42 passed in 21s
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
- Нет разграничения задач по owner в таблице `tasks`; в текущем профиле
  владелец один.
- Только один процесс сервера на одну SQLite-базу.
- Webhook-доставка at-least-once: при аварии между отправкой и подтверждением
  возможна повторная отправка с тем же `eventId`; получатель дедуплицирует по
  `webhook-id`/`eventId`.
- Нет replay/cursor-истории для подписок: `cursor` всегда `null`.
- Нет polling/streaming режимов MCP Events — только webhook.
- Нет реальных исполнителей ИИ. `register_test_task` ничего не запускает.
- Rate limiter логина хранится в памяти и сбрасывается при рестарте; Nginx
  rate limit остаётся вторым рубежом.
- Legacy-сессии живут в памяти процесса; MCP 2.0 stateless, но SQLite-состояние
  привязано к одному экземпляру.
- `/revoke` в SDK требует поле `client_secret` даже для public client; клиенты,
  которые его опускают, получат 400. Access/refresh tokens всё равно истекают.

## Дальнейший план

Кратко; подробно — [docs/roadmap.md](docs/roadmap.md).

1. **0.2 — auth hardening.** Завершить OAuth production-профиль, добавить
   аудит-лог, очистку старых клиентов, multi-tenant principals.
2. **0.3 — адаптеры исполнителей.** Стабильный интерфейс `ExecutorAdapter`,
   allowlist возможностей, отдельные процессы/пользователи, никакой подмены
   провайдера. Кандидаты: OpenCode Free, OpenCode Go, официальный Antigravity
   CLI, Alibaba — только при допустимых условиях использования.
3. **0.4 — наблюдаемость и надёжность.** Метрики, structured logs, replay
   курсоров, dead-letter, несколько воркеров с lease.
4. **0.5 — production-операции.** Бэкапы, ротация ключей, алерты, нагрузочные
   тесты, multi-replica.

## Лицензия

MIT. См. [LICENSE](LICENSE).