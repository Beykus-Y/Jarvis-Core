# Безопасность Jarvis Core

## 1. Границы этапа

Jarvis Core — локальный процесс, который публикуется через Nginx по адресу
`https://jarvis.beykus.fun`. Приложение слушает только `127.0.0.1:8765`.
Публичный hostname без OAuth запрещён на уровне конфигурации.

Доверенная поверхность:

- loopback-интерфейс;
- Nginx как единственный внешний вход;
- owner-пароль;
- локальная SQLite и ключ шифрования.

Не доверяются:

- любые входные JSON-RPC параметры;
- OAuth redirect URI и DCR metadata без проверки;
- callback URL подписчиков;
- DNS-ответы;
- содержимое webhook-ответов;
- заголовки прокси, если `JARVIS_TRUST_PROXY_HEADERS` выключен.

## 2. Authorization

### OAuth 2.1

- Authorization Code + PKCE S256.
- Dynamic Client Registration (RFC 7591).
- Public clients (`token_endpoint_auth_method=none`) и confidential clients
  (`client_secret_post`/`client_secret_basic`).
- Access tokens — opaque, 256-bit random, хранятся только как SHA-256.
- Refresh tokens — opaque, 384-bit random, хранятся только как SHA-256,
  ротируются при refresh; старый отзывается.
- Authorization codes — одноразовые, TTL 300 с, хранятся как SHA-256.
- Access token TTL — 1 час; refresh — 30 дней.
- Все токены привязаны к RFC 8707 resource `https://jarvis.beykus.fun/mcp`.
- Bearer middleware отвергает токены с другим resource.
- `/revoke` отзывает access и refresh.

### Scopes

| Scope | Доступ |
| --- | --- |
| `jarvis.read` | discovery, ping, server info, task status/result, events/list |
| `jarvis.write` | register_test_task, events/subscribe, events/unsubscribe |
| `jarvis.maintenance` | operator-only drain and resume; omitted from OAuth defaults |

`jarvis.read` требуется глобально для `/mcp`. Write-проверки выполняются в
каждом обработчике. `jarvis.write` не даёт права на drain/resume; для этого
нужно явно выданное `jarvis.maintenance`. При `auth_mode=none` эти MCP tools
не регистрируются.

### Owner login

- Пароль не хранится: только scrypt-хеш (`N=16384, r=8, p=1`, 32-byte digest).
- Хеш передаётся через `JARVIS_OAUTH_PASSWORD_HASH`, не через CLI-аргумент.
- Сравнение — constant-time.
- Login page:
  - `Cache-Control: no-store`;
  - `form-action` разрешает только `self` и точный ChatGPT callback
    `https://chatgpt.com/connector_platform_oauth_redirect`; wildcard запрещён;
  - успешный POST отвечает `303 See Other`, чтобы Edge корректно выполнил
    redirect после пароля;
  - CSP `default-src 'none'; form-action 'self'; frame-ancestors 'none'`;
  - `X-Frame-Options: DENY`;
  - `Referrer-Policy: no-referrer`;
  - request_id — случайный, одноразовый, TTL 10 минут.
- Ошибка пароля не раскрывает существование клиента/запроса.
- Throttle: 10 неудач за 300 с на IP (в памяти), плюс Nginx `limit_req`.

### DCR

- `/register` открыт, но авторизация всё равно требует owner-пароль.
- Redirect URI: HTTPS или loopback HTTP, без fragment, до 20 штук.
- Максимум 100 клиентов.
- Client secrets хранятся зашифрованными (AES-256-GCM), не plaintext.
- Nginx ограничивает частоту регистраций.

### Ограничения auth

- Один owner principal (`JARVIS_OAUTH_SUBJECT`, по умолчанию `owner`).
- Нет multi-tenant разграничения задач.
- Нет mTLS.
- Нет token introspection endpoint.
- Rate limiter логина in-memory; после рестарта счётчик сбрасывается, Nginx
  остаётся вторым рубежом.
- SDK `/revoke` требует `client_secret` даже для public client.
- DCR не ограничен allowlist'ом redirect-хостов, кроме HTTPS/loopback правила.
  Для публичного production стоит добавить allowlist при появлении реальных
  клиентов.

## 2.1 Agent execution isolation

- Control (MCP + supervisor) and executor worker are separate systemd units,
  processes, and UIDs. The public MCP request never owns the agent process.
- Control runs as `jarvis-core`; worker runs as dedicated `jarvis-exec`.
  Neither runs as `jarvis`. `ProtectHome=true` prevents access to
  `/home/jarvis`, GitHub credentials, SSH keys, and user OpenCode auth.
- `/var/lib/jarvis-core` is 0700 `jarvis-core`; the worker cannot read SQLite,
  `secrets.key`, control env, OAuth control data, or control HOME.
- The worker env file is separate from the control env. It contains no
  `JARVIS_DATA_DIR`, DB path, OAuth password hash, or webhook secrets.
- OpenCode runs under `jarvis-exec` with its own HOME and minimal sanitized
  environment; control secrets are not forwarded.
- The public MCP accepts only a project name under `JARVIS_PROJECTS_ROOT`, an
  exact allowlisted `provider/model`, and bounded prompt/timeout fields. It does
  not accept paths, shell, SSH, or CLI flags.
- Every real task uses an isolated git worktree under `JARVIS_WORKTREES_ROOT`.
- The worker owns the OpenCode process group and kills it on timeout/cancel/
  shutdown. The control supervisor handles only specs/heartbeats/cancel files.
- The worker is a system unit and joins the system-level
  `jarvisworkers.slice`, which owns the one shared `MemoryMax=2G`,
  `CPUQuota=200%` budget. A same-named user-manager slice is a different cgroup
  hierarchy; the old user executor must be stopped before cutover. There is no
  per-agent or per-worker second 2 CPU/2 GiB limit. Initial concurrency is 1.
- Large stdout/stderr/session artifacts stay under the task artifact root and are
  served only through bounded offset/limit log tools.
- A crashed/unknown process outcome becomes `interrupted`; it is never retried
  automatically when duplicate side effects are possible.
- Google Sheets/Google API access is absent by design; the orchestrator owns the
  global journal.

## 3. MCP surface

Разрешены только:

- `ping`
- `get_server_info`
- `register_test_task`
- `get_task_status`
- `get_task_result`
- `events/list`
- `events/subscribe`
- `events/unsubscribe`
- `list_agent_executors`
- `list_agent_models`
- `start_agent_task`
- `get_agent_task_status`
- `get_agent_task_result`
- `get_agent_task_log`
- `cancel_agent_task`
- `list_active_agent_tasks`
- `get_agent_limits`

Публичный MCP не предоставляет shell. Реальный OpenCode worker может использовать
собственные инструменты внутри изолированного worktree в рамках разрешённого
проекта; это поведение самого агента, а не MCP-инструмент и не произвольный
shell от публичного клиента.

Запрещено добавлять в MCP:

- Bash/shell;
- произвольное чтение/запись файлов;
- запуск кода;
- управление системой;
- доступ к чужим репозиториям/конфигурациям;
- реальные модели вне точного allowlist и без разрешения владельца.

`register_test_task` не принимает команд, путей или URL. Это только запись в
SQLite с задержкой и генерацией события.

`start_agent_task` не принимает произвольный путь/команду: только allowlisted
project name и точный provider/model. Реальное исполнение происходит в
отдельном worker-процессе под UID `jarvis-exec`, а не в MCP/supervisor.

`sync_project` и `start_agent_task(remote_branch=...)` (либо с каноническим
`base_ref=refs/remotes/origin/<branch>`) обращаются только к
настроенному `origin` allowlist-проекта и одному проверенному имени branch.
Fetch выполняется без интерактивного prompt, тегов и submodule; ref обновляется
только после проверки fast-forward. Оба пути проходят maintenance admission и
общий межпроцессный lock проекта. Они не переключают `HEAD` и не изменяют
активное дерево; task получает сохранённый commit SHA и создаёт worktree из него.

## 4. Webhook SSRF

Проверки:

- URL absolute HTTPS (dev loopback HTTP — только явным флагом);
- запрещены credentials и fragment;
- порт 1–65535;
- hostname IDNA;
- DNS-резолвинг перед каждой попыткой;
- **все** адреса должны быть public;
- private, loopback, link-local, multicast, reserved, CGNAT запрещены;
- соединение пинится на проверенный IP;
- TLS использует исходный hostname (SNI + проверка сертификата);
- redirects не следуются;
- proxy не используется;
- response body ограничен 64 KiB;
- timeout 10 с;
- при DNS rebinding на этапе доставки подписка деактивируется.

`http://127.0.0.1` разрешается только если:
- включён `JARVIS_ALLOW_LOOPBACK_HTTP_WEBHOOKS`;
- hostname явно `127.0.0.1`, `localhost` или `::1`;
- все resolved addresses — loopback.

## 5. Webhook integrity

- Standard Webhooks HMAC-SHA256.
- Подпись покрывает `webhook-id`, timestamp и точные байты тела.
- `webhook-id` = `eventId`, стабилен между retry.
- Секрет — `whsec_` + base64 24–64 байта.
- Секрет хранится AES-256-GCM.
- При ротации секрета в течение grace-периода подпись содержит обе подписи
  через пробел.
- Получатель должен:
  - проверить подпись;
  - отклонить timestamp старше 5 минут;
  - дедуплицировать по `webhook-id`;
  - ответить `2xx` только после принятия.

## 6. Секреты и ключи

| Секрет | Хранение |
| --- | --- |
| Owner password | scrypt hash в env |
| OAuth client secret | AES-256-GCM в SQLite |
| Access/refresh token | SHA-256 в SQLite |
| Authorization code | SHA-256 в SQLite |
| Webhook secret | AES-256-GCM в SQLite |
| Encryption key | `secrets.key`, 0600 |
| TLS key | Let's Encrypt, управляется системой |

Правила:

- не логировать токены, пароли, секреты, тела verification;
- не возвращать секреты в tool results;
- не коммитить `.env`, `secrets.key`, SQLite;
- бэкапить `jarvis.db` и `secrets.key` вместе;
- при компрометации ключа — перевыпустить подписки/клиентов.

## 7. Reverse proxy

- Nginx терминирует TLS; приложение не слушает public интерфейс.
- Публичный origin фиксирован конфигурацией, а не заголовками.
- `Host` allowlist включает `jarvis.beykus.fun`, `localhost`, `127.0.0.1`.
- `Origin` allowlist включает публичный origin и локальный Inspector.
- `X-Forwarded-For` используется только для throttle login и только при
  `JARVIS_TRUST_PROXY_HEADERS=1`.
- Nginx:
  - HSTS, nosniff, no-referrer, DENY framing;
  - rate limits на OAuth;
  - 404 на arbitrary paths;
  - request body 1 MiB;
  - proxy buffering off;
  - длинные timeouts для SSE.

## 8. Systemd hardening

Пример unit:

- отдельный пользователь `jarvis-core`;
- `NoNewPrivileges`;
- `ProtectSystem=strict`, `ProtectHome=true`;
- `PrivateTmp`, `PrivateDevices`;
- `ProtectKernelTunables/Modules/ControlGroups/Clock/Hostname`;
- `RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX`;
- `CapabilityBoundingSet=`, `AmbientCapabilities=`;
- `MemoryMax=512M`, `CPUQuota=50%`, `TasksMax=64`;
- запись только в `/var/lib/jarvis-core`.

Unit не устанавливается автоматически. См. `deploy/`.

## 9. Что не делать

- Не выставлять `127.0.0.1:8765` напрямую в интернет.
- Не запускать с `JARVIS_AUTH_MODE=none` на публичном hostname — конфигурация
  это запрещает, не обходите проверку.
- Не отключать `JARVIS_TRUST_PROXY_HEADERS` при работе за Nginx, если нужен
  корректный throttle по IP (но доверять заголовку можно только от локального
  прокси).
- Не включать `JARVIS_ALLOW_LOOPBACK_HTTP_WEBHOOKS` в production.
- Не добавлять shell/file tools.
- Не использовать чужие API-ключи и не подменять провайдеров.
- Не публиковать `.env`, ключи, БД, логи с токенами.
- Не менять nginx/systemd/firewall автоматически из агента.

## 10. Incident response

1. Остановить `jarvis-core`.
2. Отозвать OAuth-клиентов/токены (удалить `oauth_*` или вызвать `/revoke`).
3. Сменить owner-пароль и перезапустить.
4. Перевыпустить webhook-подписки с новыми секретами.
5. Проверить `webhook_deliveries.last_error`, `metrics`, журнал Nginx.
6. При утечке `secrets.key` — заменить ключ и перешифровать/перевыпустить
   секреты; старые подписки считать скомпрометированными.
7. Проверить, не была ли изменена конфигурация Nginx/systemd.
8. Задокументировать инцидент и временную шкалу.

## 11. Остаточные риски

- Один owner; MCP и supervisor — два процесса на одну SQLite-базу, без
  multi-replica деплоя.
- SQLite не заменяет внешний аудит-лог.
- DCR без allowlist redirect-хостов.
- In-memory login throttle.
- OAuth SDK 2.3.0 имеет известное поведение `/revoke` с обязательным
  `client_secret`.
- Access tokens нельзя отозвать по списку всех сессий через UI; только
  `/revoke` или удаление строк.
- Webhook delivery at-least-once.
- Нет формальной пентест-проверки.
