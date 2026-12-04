# Quota Manager

Quota Manager — общий слой Jarvis Core для нормализованных снимков лимитов
Codex и OpenCode. Он не запускает модели, не сбрасывает квоты и не принимает
решения о выборе модели или повторе. Оркестратор получает снимки через MCP и
сам решает, что делать с `stale`, `rate_limited` или `unknown`.

## Контракт

Ключ области: `provider + subscription + opaque scope + bucket`.
`scope` — локальный непрозрачный идентификатор (для Codex задаётся
`JARVIS_CODEX_QUOTA_SCOPE`, для OpenCode строится как хэш workspace), а не
account/workspace ID, email или путь.

Нормализованное окно содержит:

- `bucket`, `window`, `window_kind`, `window_minutes`;
- `used_percent`, `remaining_percent`;
- `raw_percent` и `raw_percent_semantics` (`used`, `remaining` или `unknown`);
- `remaining_absolute` и `unit`, если провайдер их реально отдал;
- `limited`, `resets_at` в UTC ISO-8601;
- `status`.

Статусы снимка/окна: `fresh`, `stale`, `unavailable`, `unauthorized`,
`rate_limited`, `unsupported`. Отсутствующее значение — `null`, не ноль.
Сырой процент OpenCode (`percent`) не трактуется как used/remaining, пока
адаптер не подтвердил семантику; он сохраняется только как raw/unknown.

Провайдеры, подписки, бакеты и окна никогда не складываются. Codex
`rateLimitsByLimitId` — основной multi-bucket вид; `rateLimits` используется
только как fallback при отсутствии multi-bucket. `windowKind` выводится из
`windowDurationMins`, а не из предположения о «5h/weekly/monthly».

## Адаптеры

### Codex

`CodexQuotaAdapter` запускает только официальный `codex app-server` через
stdio JSON-RPC с обязательным handshake:

```text
initialize -> initialized -> account/rateLimits/read
```

Коллектор не вызывает `turn/start`, не выполняет login/logout, не меняет
аккаунт, не потребляет reset credits, не покупает кредиты и не открывает
сетевой listener. Для него нужен отдельный `HOME`
(`JARVIS_CODEX_QUOTA_HOME`) и отдельная учётная запись; worker не получает этот
HOME и не читает эти учётные данные. По умолчанию сбор выключен
(`JARVIS_CODEX_QUOTA_ENABLED=false`).

До отдельной проверки соответствия account/workspace/bucket нельзя утверждать,
что измеренный Codex CLI относится именно к Codex Cloud. Поэтому такие снимки
остаются локальной областью с явным `source=codex-app-server`.

### OpenCode

`OpenCodeQuotaAdapter` использует существующий read-only вызов:

```text
opencode api --standalone GET /api/experimental/usage/limits
```

CLI запускается с минимальным окружением и фиксированными аргументами.
Free/Go (и другие известные пространства) остаются раздельными; rolling,
weekly, monthly — отдельные окна. OpenCode timestamps трактуются как
миллисекунды. Кредиты/бюджеты и стоимость не смешиваются с процентом лимита.

Lifecycle-снимки реального worker остаются зоной issue #7. Этот адаптер не
добавляет второй сборщик в worker/supervisor/publisher. План интеграции:
нормализованный снимок #7 передаётся в тот же репозиторий/шину как отдельный
`source`, без повторного запуска CLI и без смешивания с on-demand снимком.

## Кэш, refresh и история

- TTL кэша: `JARVIS_QUOTA_CACHE_TTL_SECONDS` (по умолчанию 60).
- Один одновременный refresh на `provider/provider-scope` (single-flight).
- Force refresh — управляемое измерение, не сброс квоты.
- Таймаут: `JARVIS_QUOTA_REFRESH_TIMEOUT_SECONDS`.
- `429`/`Retry-After` учитывается: до истечения cooldown новый сбор не
  запускается.
- Последний успешный снимок сохраняется как `stale` при ошибке.
- История хранит только нормализованные снимки и ограничена
  `JARVIS_QUOTA_HISTORY_LIMIT` на provider/scope/bucket; выдача — cursor
  pagination.

## Before/after

`capture_quota_snapshot` принимает `correlation_id` запуска и `phase`
(`before`/`after`). Jarvis Core не управляет жизненным циклом Cloud.
After-снимок возвращает `scope_delta` только если совпали scope, bucket,
window kind и reset-состояние, а измерения полны и монотонны. Иначе дельта
помечается несопоставимой. Даже сопоставимая дельта имеет
`attribution=scope_delta` и `agent_attribution=false`: отсутствие локального
перекрытия само по себе не доказывает расход конкретного агента.

## MCP

- `get_quota_status` — read-only статус (кэш/сбор по TTL).
- `refresh_quota` — write-scope force refresh.
- `get_quota_history` — read-only bounded history.
- `capture_quota_snapshot` — write-scope before/after.

Новые снимки публикуют `quota.snapshot` через общую MCP Events шину.
Подписки фильтруются по `provider`, `scope`, `bucket`, `correlation_id`,
`phase`. `event_id` стабилен для снимка/окна, повторная публикация
дедуплицируется. Payload не содержит credentials, raw auth/envelope, путей,
email, реальных account/workspace ID или секретов.

## Ограничения MVP

- Реальный Codex login и реальные платные измерения не запускаются в тестах;
  используются versioned fixtures/fake JSON-RPC, fake probe и временная SQLite.
- Семантика OpenCode `percent` остаётся unknown до подтверждения схемой.
- Сетевой app-server, WebSocket и удалённый Codex не поддерживаются.
- Автоматический retry при `429` не выполняется.
- Production deployment, systemd, Nginx, OAuth, panel и рабочая SQLite не
  затрагиваются.
