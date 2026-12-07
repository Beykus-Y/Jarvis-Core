# MCP Events в Jarvis Core

Реализация следует публичной документации OpenAI MCP Events и draft
`experimental-ext-triggers-events`, в объёме, который поддерживает интеграция
ChatGPT: **webhook delivery**. Polling, streaming и control-уведомления `gap` /
`terminated` не реализуются.

## 1. Capability и методы

`server/discover` (MCP 2.0) и `initialize` (legacy) возвращают:

```json
{
  "capabilities": {
    "tools": {},
    "events": {}
  }
}
```

Методы на том же `/mcp`:

| Метод | Назначение |
| --- | --- |
| `events/list` | Каталог событий и схемы |
| `events/subscribe` | Создать/обновить webhook-подписку |
| `events/unsubscribe` | Идемпотентно остановить подписку |

## 2. Каталог

Доступны события:

- `task.started` — реальный процесс запущен;
- `task.completed` — успешное завершение (симуляция или реальный executor);
- `task.failed` — ненулевой exit, timeout, memory limit, ошибка старта;
- `task.cancelled` — отмена до/во время выполнения;
- `task.interrupted` — supervisor shutdown/restart или неизвестный исход.

`task.started` и терминальные события реального исполнителя содержат
аддитивное поле `quota` (`schema_version: 1`): нормализованный снимок
workspace-квоты OpenCode до запуска и, для терминальных событий, после.
Снимок содержит три окна (`rolling_5h`, `weekly`, `monthly`), UTC
`measured_at`/`resets_at`, raw `percent` с явной семантикой, `limited` и
статус. Сырые конверты, workspace IDs/URL, токены и бюджеты не публикуются.
До/после — общие для workspace, не индивидуальный расход агента. Подробнее:
[docs/agents.md](agents.md#6-events).

Общая схема фильтра для всех событий — необязательный `task_id`.

Пример `task.completed`:

```json
{
  "name": "task.completed",
  "description": "A safe simulated Jarvis test task finished...",
  "delivery": ["webhook"],
  "inputSchema": {
    "type": "object",
    "properties": {
      "task_id": {
        "type": "string",
        "minLength": 1,
        "maxLength": 128
      }
    },
    "additionalProperties": false
  },
  "payloadSchema": {
    "type": "object",
    "properties": {
      "task_id": { "type": "string" },
      "run_id": { "type": "string" },
      "executor": { "type": "string" },
      "provider": { "type": "string" },
      "subscription": { "type": ["string", "null"] },
      "model": { "type": "string" },
      "reasoning": { "type": ["string", "null"] },
      "session_id": { "type": ["string", "null"] },
      "started_at": { "type": ["string", "null"], "format": "date-time" },
      "finished_at": { "type": "string", "format": "date-time" },
      "duration_ms": { "type": ["integer", "null"] },
      "exit_code": { "type": ["integer", "null"] },
      "stop_reason": { "type": "string" },
      "usage": { "type": "object" },
      "resource_usage": { "type": "object" },
      "status": { "type": "string", "enum": ["completed"] },
      "label": { "type": ["string", "null"] },
      "completed_at": { "type": "string", "format": "date-time" },
      "result_available": { "type": "boolean" },
      "message": { "type": "string" }
    },
    "required": [
      "task_id", "status", "label", "completed_at",
      "result_available", "message"
    ],
    "additionalProperties": false
  }
}
```

Аргументы подписки — фильтры. Сервер применяет их до постановки доставки:
все указанные ключи должны присутствовать в payload и совпадать по значению.
`arguments: {}` означает «все задачи».

## 3. Подписка

Запрос:

```json
{
  "jsonrpc": "2.0",
  "id": 2,
  "method": "events/subscribe",
  "params": {
    "name": "task.completed",
    "arguments": {},
    "delivery": {
      "mode": "webhook",
      "url": "https://receiver.example.com/hooks/jarvis",
      "secret": "whsec_<base64 24-64 bytes>"
    },
    "ttlMs": 60000,
    "cursor": null,
    "_meta": {
      "io.modelcontextprotocol/protocolVersion": "2026-07-28",
      "io.modelcontextprotocol/clientCapabilities": {}
    }
  }
}
```

Ответ:

```json
{
  "id": "sub_<deterministic>",
  "refreshBefore": "2026-12-04T13:00:00.000Z",
  "cursor": null,
  "truncated": false
}
```

Свойства:

- ID детерминирован по `(principal, callback_url, name, canonical arguments)`.
- Повторный subscribe с тем же ключом — идемпотентный refresh: обновляются TTL,
  секрет и active-флаг. Дубль не создаётся.
- `ttlMs` отсутствует → TTL по умолчанию 3600 с.
- `ttlMs: null` → бессрочная подписка; сервер хранит её в SQLite.
- TTL ограничивается `[60, 86400]` секундами.
- `cursor` не поддерживается и всегда `null`.
- `refreshBefore` — авторитетный срок; после него подписка перестаёт доставлять.
- Секрет обязан иметь формат Standard Webhooks: `whsec_` + base64 от 24–64
  случайных байт.
- В OAuth-режиме нужен scope `jarvis.write`.
- Ключ подписки включает authenticated subject; подписки разных principals
  изолированы.

### Ограничение количества

Не более 100 активных подписок на principal (настраивается). При превышении:

```json
{"code": -32025, "message": "Subscription limit reached",
 "data": {"limit": "subscriptions", "max": 100}}
```

## 4. Проверка callback URL

Перед сохранением подписки сервер отправляет:

```http
POST <callback_url>
Content-Type: application/json
webhook-id: msg_verification_<random>
webhook-timestamp: <unix seconds>
webhook-signature: v1,<base64 HMAC-SHA256>
X-MCP-Subscription-Id: sub_...
```

Тело:

```json
{"type": "verification", "challenge": "<single-use random>"}
```

Получатель обязан ответить `2xx` и вернуть тот же challenge:

```json
{"challenge": "<single-use random>"}
```

Проверки:

- challenge сравнивается в constant time;
- запрос одноразовый и удаляется независимо от результата;
- срок жизни challenge — 300 с;
- успешная проверка кэшируется на 10 минут по `(principal, callback_url)`,
  чтобы refresh не дёргал endpoint повторно;
- ошибка возвращается как JSON-RPC `-32015` с `data.reason`:
  `challenge_failed`, `timeout`, `connection_refused`, `tls_error`,
  `http_4xx`, `http_5xx` и т.п.

Malformed URL, HTTP вне loopback, private address и неверный секрет — это
`-32602 InvalidParams`, а не `-32015`.

## 5. Доставка

При завершении задачи создаётся событие:

```json
{
  "eventId": "evt_...",
  "name": "task.completed",
  "timestamp": "2026-12-04T12:00:00.000Z",
  "data": {
    "task_id": "task_...",
    "status": "completed",
    "label": null,
    "completed_at": "2026-12-04T12:00:00.000Z",
    "result_available": true,
    "message": "Safe simulated test task completed..."
  },
  "cursor": null
}
```

Заголовки:

| Заголовок | Значение |
| --- | --- |
| `Content-Type` | `application/json` |
| `webhook-id` | `eventId` |
| `webhook-timestamp` | Unix seconds попытки |
| `webhook-signature` | `v1,` + base64 HMAC-SHA256 |
| `X-MCP-Subscription-Id` | ID подписки |

Подпись:

```text
HMAC-SHA256(
  key = base64decode(secret after "whsec_"),
  message = webhook_id + "." + timestamp + "." + raw_request_body
)
```

Тело сериализуется один раз; подписываются и отправляются одни и те же байты.
Лимит — 256 KiB.

### Семантика доставки

- Каждое событие отправляется отдельным POST.
- Успех — любой `2xx`.
- `3xx`, `410`, `413` — не ретраятся.
- `408`, `425`, `429`, `5xx` — ретраятся.
- Сетевые ошибки, timeout, TLS, DNS — ретраятся.
- Прочие `4xx` — abandoned.
- Максимум 5 попыток, exponential backoff, capped.
- Каждая попытка получает свежий `webhook-timestamp` и подпись, но тот же
  `eventId`.
- При аварии между POST и фиксацией результата возможна повторная отправка.
  Это **at-least-once**; получатель должен дедуплицировать по `webhook-id` или
  `eventId`.
- Уникальный индекс `(event_id, subscription_id)` не даёт поставить одно
  событие дважды в нормальном режиме.

### Защита от SSRF

- Только `https`, кроме явного dev-флага для loopback HTTP.
- Запрещены credentials и fragment в URL.
- DNS резолвится перед каждой попыткой.
- Все полученные адреса должны быть публичными; смешанный DNS отклоняется.
- Соединение идёт на проверенный IP, TLS SNI остаётся исходным hostname.
- Redirects не следуются.
- Proxy не используется.
- Проверка повторяется при каждой доставке, чтобы исключить DNS rebinding.

## 6. Отписка

```json
{
  "jsonrpc": "2.0",
  "id": 3,
  "method": "events/unsubscribe",
  "params": {
    "name": "task.completed",
    "arguments": {},
    "delivery": {"mode": "webhook", "url": "https://receiver.example.com/hooks/jarvis"}
  }
}
```

Операция идемпотентна: неизвестная/уже удалённая подписка возвращает `{}`.
После отписки pending/delivering доставки переводятся в `cancelled`.

## 7. Диагностика терминальной доставки

Read-only MCP-инструмент `get_task_event_delivery` принимает `task_id` и
необязательный `run_id`. Он показывает последнее терминальное событие задачи
(`task.completed`, `task.failed`, `task.cancelled`, `task.interrupted`) и только
те строки `webhook_deliveries`, которые принадлежат подпискам текущего
principal.

```json
{
  "task_id": "agent_...",
  "run_id": "run_...",
  "event_found": true,
  "event": {
    "event_id": "evt_...",
    "name": "task.completed",
    "occurred_at": "2026-12-04T12:00:00.000Z",
    "run_id": "run_..."
  },
  "status": "pending",
  "deliveries": [
    {
      "subscription_id": "sub_...",
      "status": "pending",
      "attempts": 2,
      "last_attempt_at": null,
      "delivery_state_updated_at": "2026-12-04T12:00:01.000Z",
      "next_attempt_at": "2026-12-04T12:00:03.000Z",
      "delivered_at": null,
      "reason": "http_500"
    }
  ]
}
```

`status` доставки нормализуется в `pending`, `sent`, `abandoned` или
`not-subscribed`. `event_found` различает отсутствие терминального события
(`false`) и записанное событие без доставок собственных подписок (`true` при
`status: "not-subscribed"`); факт наличия или ошибки чужих подписок не
раскрывается. Для `pending` поле `pending_phase` различает ещё не
захваченную запись (`awaiting_dispatch` или `scheduled`), текущую
попытку (`in_flight`) и повтор (`retry_due` или `retry_scheduled`).
Для `in_flight` `last_attempt_at` показывает захват записи диспетчером,
не время сетевого запроса. Для других фаз отдельного времени прошлого
захвата в схеме нет, поэтому оно остаётся `null`.
`delivery_state_updated_at` отражает любое изменение состояния доставки.

Когда есть доставка собственных подписок, `dispatcher` показывает
состояние цикла (`running`, `not_running`, `exited`), начало и конец
последней итерации и время последней ошибки с фиксированным кодом.
`scope: "serving_process"` означает, что другие процессы не измеряются.
Отсутствие локального цикла не доказывает остановку всех диспетчеров;
`running` не доказывает, что доставка конкретного события началась.
Снимок сбрасывается при запуске локального цикла.
Ответ не содержит callback URL, секретов, payload события, произвольных
`last_error` и серверных путей. Диагностика не создаёт событий, не меняет
retry/backoff и не выполняет replay. Если SQLite не поддерживает JSON1,
инструмент завершает запрос безопасной ошибкой и не сканирует всю историю
outbox в памяти.

## 8. Хранение и восстановление

Таблицы:

- `subscriptions` — подписки, зашифрованный секрет;
- `callback_verifications` — кэш проверок;
- `callback_challenges` — одноразовые challenge;
- `event_occurrences` — outbox событий;
- `webhook_deliveries` — очередь доставок и попытки;
- `metrics` — счётчики.

При старте:

1. `delivering` → `pending`;
2. истёкшие подписки деактивируются;
3. pending-доставки неактивных подписок отменяются;
4. worker продолжает очередь;
5. TaskService восстанавливает `scheduled` и потерянные completion-события.

## 9. Ошибки

| Код | Значение |
| --- | --- |
| `-32602` | Неверные аргументы/URL/секрет/имя события |
| `-32015` | Callback verification failed; причина в `data.reason` |
| `-32024` | Нет scope `jarvis.write` |
| `-32025` | Достигнут лимит подписок |

Код `-32015` выбран по документации OpenAI MCP Events. Более новый draft
использует `-32027`; при переходе на финальную спецификацию код будет
пересмотрен с сохранением совместимости.

## 10. Совместимость с ChatGPT

- `capabilities.events` добавлен в оба вида discovery.
- Webhook — единственный delivery mode.
- `events/*` работают поверх MCP 2.0 `2026-07-28` и legacy handshake.
- В OAuth-режиме все методы требуют Bearer token; write-операции — scope
  `jarvis.write`.
- Callback URL должен быть публичным HTTPS. Локальный HTTP допускается только
  флагом `--allow-loopback-http-webhooks` для разработки.
- Ответы `events/*` на MCP 2.0 содержат `resultType: complete` (требование
  протокола), на legacy — нет.

## 11. Ограничения

- нет replay/cursor;
- нет polling/streaming;
- нет `gap`/`terminated`;
- нет batch delivery;
- worker может работать в MCP-процессе и supervisor; SQLite claim/lease
  сериализует доставку и не допускает дублей;
- при потере `secrets.key` сохранённые webhook-секреты не расшифровать.
