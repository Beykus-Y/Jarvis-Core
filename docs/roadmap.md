# Roadmap Jarvis Core

## Текущее состояние: 0.1 + production-auth

Реализовано:

- MCP 2.0 `2026-07-28` и legacy initialize;
- Streamable HTTP `/mcp`;
- пять безопасных инструментов;
- MCP Events: list/subscribe/unsubscribe, webhook, подписи, verification,
  retry, dedupe, restart recovery;
- SQLite: задачи, события, подписки, доставки, метрики;
- OAuth 2.1 Authorization Code + PKCE, DCR, refresh rotation, revocation;
- OAuth discovery metadata;
- scopes `jarvis.read` / `jarvis.write`;
- публичный URL `https://jarvis.beykus.fun`, Nginx и systemd примеры;
- 42 автоматических теста, включая полный OAuth flow и restart recovery.

Ограничения перечислены в README. Production-развёртывание выполняется вручную
по `deploy/README.md`; агент не меняет систему.

## 0.2 — Auth hardening и эксплуатация

Цели:

1. Multi-tenant principals:
   - отдельный `subject` для каждого владельца;
   - `principal` в задачах, подписках, аудите;
   - изоляция `get_task_*` по principal.
2. OAuth:
   - allowlist redirect-хостов для DCR;
   - аудит-лог регистраций/авторизаций/отзывов;
   - очистка старых клиентов и токенов;
   - корректный revocation для public clients (обход SDK-особенности);
   - token introspection для диагностики;
   - опционально внешний IdP (OIDC) вместо локального owner-пароля.
3. Rate limiting:
   - persistent login throttle;
   - лимиты на подписки/события;
   - Nginx + приложение.
4. Operations:
   - health/readiness endpoint без утечки данных;
   - structured JSON logs без секретов;
   - backup/restore документация;
   - ротация ключа шифрования.

Критерии приёмки:

- read-only и write токены изолированы;
- чужой principal не видит задачи/подписки;
- OAuth discovery проходит в MCP Inspector и ChatGPT;
- revoked token немедленно даёт 401;
- login brute force ограничен и после рестарта.

## 0.3 — Реальные адаптеры исполнителей

Каркас уже есть: `ExecutorAdapter`, `ExecutorRegistry` и безопасный
`SimulatedTestExecutor`. Цель этапа — добавить реальные адаптеры, не превращая
сервер в произвольное исполнение.

Интерфейс:

```python
class ExecutorAdapter(Protocol):
    name: str
    capabilities: ExecutorCapabilities
    async def submit(self, request: ExecutionRequest) -> ExecutionHandle: ...
    async def status(self, handle: ExecutionHandle) -> ExecutionStatus: ...
    async def cancel(self, handle: ExecutionHandle) -> None: ...
```

Требования:

- allowlist возможностей (read-only репозиторий, worktree, тесты, лимит времени);
- отдельный процесс/пользователь для исполнителя;
- никакого доступа к чужим репозиториям и credentials;
- явный opt-in для каждого провайдера;
- журнал «кто, что, где, сколько»;
- отмена и timeout;
- артефакты и результаты с ограничением размера;
- никакой скрытой подмены провайдера: модель/CLI всегда фиксируется в задаче;
- проверка условий использования перед включением.

Кандидаты (при допустимых условиях использования):

- **OpenCode Free** — локальный/бесплатный профиль, ограниченные квоты;
- **OpenCode Go** — платный профиль, явная конфигурация провайдера;
- **официальный Antigravity CLI** — только официальный CLI и разрешённые
  сценарии;
- **Alibaba** — только если условия использования и доступные API это
  разрешают.

Запрещено:

- выдавать один провайдер за другого;
- использовать неофициальные обёртки/обход лимитов;
- передавать чужие учётные данные;
- скрывать фактические модели и лимиты от пользователя.

Критерии приёмки:

- mock-executor проходит полный lifecycle;
- реальный адаптер включается флагом и проходит security review;
- отмена/таймаут не оставляют процессов;
- результаты и события идемпотентны;
- ошибки провайдера не раскрывают секреты.

## 0.4 — Надёжность и наблюдаемость

- Prometheus/OpenTelemetry метрики;
- structured logs с correlation ID;
- cursor replay и retention window для событий;
- dead-letter и ручной replay;
- несколько delivery workers с lease;
- multi-replica SQLite → PostgreSQL;
- rate limit по principal;
- circuit breaker для webhook;
- алерты на failed deliveries, auth failures, БД;
- load tests.

## 0.5 — Production operations

- бэкапы и restore drill;
- key rotation;
- blue/green deploy;
- canary;
- incident runbooks;
- external security review;
- публикация контейнера/пакета;
- публичный репозиторий только после отдельного решения.

## Явно вне scope

- произвольный Bash;
- файловый API;
- запуск кода из MCP;
- автоматическое изменение nginx/firewall/systemd;
- скрытая телеметрия;
- обход лицензий и квот провайдеров;
- публикация репозитория или deployment без решения владельца.