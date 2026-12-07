# AGENTS.md — правила работы с Jarvis Core

Этот файл обязателен для людей и ИИ-агентов, которые меняют репозиторий.

## Назначение проекта

Jarvis Core — исполнительный слой локального запуска разрешённых агентов по
запросу внешнего оркестратора Джарвис (ChatGPT Dots). Оркестратор принимает
решения о моделях, задачах, повторах, качестве и глобальном журнале; Jarvis Core
отвечает за процессы, изоляцию, лимиты, результаты, технические метрики и MCP
Events. Публичный production endpoint: `https://jarvis.beykus.fun/mcp`;
приложение слушает только `127.0.0.1:8765`, TLS и публикация — через Nginx.
Google Sheets/Google API в Jarvis Core не входят.

## Неподвижные ограничения

- Приложение слушает только `127.0.0.1`. `Settings` отвергает другой bind.
- Публичный hostname обязан использовать OAuth; `auth_mode=none` для
  non-loopback запрещён.
- Не добавлять MCP-инструменты для Bash, shell, чтения/записи файлов, запуска
  произвольного кода или управления системой.
- Не запускать реальные платные задачи без отдельного разрешения владельца.
- MCP не должен владеть процессом агента. Control supervisor только пишет
  task spec; OpenCode запускает отдельный worker под UID `jarvis-exec`.
- TaskService симуляции принимает только executor с `real_ai_models=False`,
  `arbitrary_shell=False`, `arbitrary_file_access=False`,
  `outbound_network=False`.
- Реальный executor не принимает путь/команду/SSH/произвольный CLI-флаг:
  только allowlisted project name и точный provider/model.
- Control data `/var/lib/jarvis-core` (SQLite/secrets/OAuth env) должна быть
  недоступна worker UID; worker env — отдельный файл без control secrets.
- Ресурсный лимит 2 CPU/2 GiB — общий system `jarvisworkers.slice`, не на
  задачу и не на каждый worker-сервис; user-слайс с тем же именем не считается
  общим бюджетом.
- Провайдерские квоты разных провайдеров/подписок не объединять; сохранять
  raw-ответ OpenCode usage limits до/после.
- Cache read/write токены хранить раздельно; JSONL разбирать потоково, не
  обрезать метрики вместе с summary.
- При неизвестном исходе процесса не делать автоматический retry; статус
  `interrupted`.
- Не читать и не экспортировать существующие учётные данные.
- Не использовать `sudo`.
- Не изменять nginx, firewall, systemd, ChatGPT, OpenCode и чужие конфигурации.
- Не затрагивать другие репозитории.
- Зависимости ставить только в `.venv` проекта.
- Не разворачивать production и не публиковать репозиторий без отдельного решения.
- Конфигурации в `deploy/` — только примеры для ручного применения.

## Техническая база

- Python `>=3.10`.
- Официальный SDK: `mcp==2.3.0` (точный pin, потому что используются
  низкоуровневые custom methods и OAuth routes).
- SQLite + WAL, схема версионируется через `PRAGMA user_version` (сейчас v4).
- Streamable HTTP, JSON responses, endpoint `/mcp`.
- MCP 2.0 / protocol `2026-07-28`: `server/discover` и per-request `_meta`.
- Legacy handshake `initialize` также поддерживается SDK (2024-11-05 … 2025-11-25).
- MCP Events: `events/list`, `events/subscribe`, `events/unsubscribe`,
  webhook-only delivery.
- OAuth 2.1 Authorization Code + PKCE S256, DCR, refresh rotation, revocation.
- Scopes: `jarvis.read` (глобально), `jarvis.write` (write tools/events).

### Важно про SDK

Не выдумывать методы SDK. Перед изменением протокольного или auth-слоя проверить
фактический API установленной версии:

```bash
.venv/bin/python -c "import inspect; from mcp.server import MCPServer; print(inspect.signature(MCPServer))"
.venv/bin/python -c "import inspect; from mcp.server.auth.provider import OAuthAuthorizationServerProvider; print(inspect.getsource(OAuthAuthorizationServerProvider))"
```

`mcp` 2.3.0 не содержит встроенного типа capability `events`. Поэтому
`src/jarvis_core/capabilities.py` добавляет только `capabilities.events = {}` в
ответы `initialize` и `server/discover`, а сами методы событий регистрируются
через официальный `add_request_handler` низкоуровневого `Server`. Не заменять
этот слой самописным JSON-RPC-сервером.

OAuth endpoints `/authorize`, `/token`, `/register`, `/revoke` и discovery
создаёт SDK через `AuthSettings` + `OAuthAuthorizationServerProvider`. Не
переписывать их вручную. Provider в `auth.py` реализует только хранение,
PKCE/redirect проверки выполняет SDK, owner login — наш `/oauth/login`.

## Структура

```text
src/jarvis_core/
  app.py           MCPServer + OAuth settings + ASGI + lifespan
  server.py        MCP tools, events/* handlers, scopes/principal
  runtime.py       жизненный цикл сервисов
  db.py            SQLite схема и миграции v1→v4
  events.py        каталог task.* событий, подписки, outbox, delivery worker
  tasks.py         безопасные тестовые задачи и восстановление
  webhooks.py      SSRF, Standard Webhooks, доставка
  auth.py          scrypt, OAuth provider, login page, tokens
  executors/       ExecutorAdapter + explicit registry + safe simulation
  agents/          real task queue, OpenCode adapter, control supervisor,
                   isolated UID worker, spool protocol, resources, worktrees,
                   metrics, MCP tools
  secrets.py       AES-256-GCM
  capabilities.py  events capability + OAuth discovery metadata
  protocol.py      Pydantic-модели events/*
  config.py        localhost, public URL, auth scopes/lifetimes
  cli.py           serve / supervisor / agent-worker / init-db / info / hash-password
tests/             pytest + HTTP/OAuth/webhook сценарии
docs/              архитектура, MCP Events, безопасность, roadmap
deploy/            Nginx/systemd/env примеры, не устанавливаются автоматически
```

## Обязательные проверки перед коммитом

```bash
.venv/bin/ruff check src tests
.venv/bin/ruff format --check src tests
.venv/bin/pytest -q
```

Все тесты должны проходить. Коммит создаётся только после успешного прогона.
Не коммитить `.venv`, SQLite, ключи, токены, пароли и секреты.

## Правила изменения протокола и auth

- Сохранять обратную совместимость имён инструментов и схем.
- Новые поля добавлять, старые не переименовывать без версии.
- `events/subscribe` обязан проверять callback URL и подписывать проверочный
  challenge.
- `task.completed` идемпотентен: одна задача — одно событие, одна доставка на
  подписку.
- Все callback-адреса проверять на SSRF непосредственно перед соединением, а не
  только при подписке.
- Секреты не логировать и не возвращать в tool results.
- Ошибки callback-проверки отдавать как `-32015` с категорией в `data.reason`.
- Не ослаблять `validate_token_resource`, PKCE, redirect URI validation и scope
  checks.
- CSP login-страницы должен разрешать только `self` и точный
  `https://chatgpt.com/connector_platform_oauth_redirect`; не заменять на `*`.
- Успешный POST `/oauth/login` обязан отвечать `303 See Other` (хотфикс Edge).
- Не хранить access/refresh tokens, authorization codes и пароли в plaintext.
- Не добавлять OAuth endpoints в обход SDK без крайней необходимости.
- Публичный URL должен быть origin-only; issuer канонизируется SDK с `/`, и
  `iss` обязан совпадать с metadata.
- При добавлении нового write-инструмента требовать `jarvis.write`.
- При добавлении нового read-инструмента достаточно глобального `jarvis.read`.

## Стиль

- Код и имена — на английском, документация — на русском.
- Публичные ошибки — типизированные исключения из `errors.py`.
- Не глотать исключения без логирования, кроме явно безопасных мест.
- Для новых зависимостей сначала обосновать необходимость и закрепить версию.