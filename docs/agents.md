# Real agent execution (0.2)

Jarvis Core is an **execution layer**, not the orchestrator. The external Jarvis
orchestrator (ChatGPT Dots) decides which model to use, how to split work, when to
retry, how to judge quality, and how to record the global journal. Jarvis Core
only launches allowed local processes, isolates them, measures them, stores local
results, and emits MCP Events.

Google Sheets and Google APIs are deliberately not part of Jarvis Core. The
orchestrator owns the global journal and analytics.

## 1. Supported executor

The first production adapter is OpenCode CLI. Verified locally against
`opencode v2.4.4`:

```text
opencode run --standalone --auto --archived --format json \
  --model provider/model[#variant] --title <title> <prompt>
opencode --version
opencode session export <session> --sanitize
opencode models
```

Facts confirmed from the installed CLI:

- `run` supports `--standalone`, `--auto`, `--archived`, `--format json`,
  `--model provider/model#variant`, `--title`, and a message argument.
- `--format json` emits JSONL events with `sessionID`.
- `step_finish` events carry token counts and cost:
  `input`, `output`, `reasoning`, `cache.read`, `cache.write`. Cache read and
  write are stored and emitted as separate fields, never merged.
- `opencode api --standalone GET /api/experimental/usage/limits` is verified on
  v2.4.4; the worker records the raw per-provider response before/after a task.
  Missing fields remain unknown.
- `session export --sanitize` is available for best-effort session artifacts.
- `--standalone` is mandatory: otherwise the agent may run in a shared
  background OpenCode server, outside the supervisor process group.

Reasoning is the documented OpenCode model **variant** suffix
(`provider/model#variant`). Jarvis Core does not invent a separate reasoning flag.

The allowlist is exact (`JARVIS_OPENCODE_ALLOWED_MODELS`). A task cannot select an
arbitrary provider or model. Multiple providers are supported by one adapter:
`opencode`, `opencode-go`, `alibaba-token-plan`, etc. Limits are reported per
provider/subscription and never merged.

## 2. Process model

```text
Dots / MCP client
      │  start_agent_task (returns immediately)
      ▼
MCP service (jarvis-core.service, UID jarvis-core)
      │  INSERT agent_tasks(status='queued')
      ▼
SQLite + secrets.key (0700 jarvis-core, worker cannot read)
      ▲
      │  claim queued task, prepare worktree/spec, heartbeat, finalize
Supervisor (jarvis-core-supervisor.service, UID jarvis-core)
      │  writes launch.json + cancel/heartbeat files, no OpenCode spawn
      ▼
/var/lib/jarvis-worker/tasks/<task_id>/ (group jarvis-worker, 2770)
      ▲
      │  separate UID jarvis-exec, no DB/secrets/OAuth control env
Worker (jarvis-core-worker.service, UID jarvis-exec)
      ├── subprocess.Popen(opencode run --standalone ..., new session)
      ├── stdout.log / stderr.log / session.json
      ├── limits before/after via OpenCode usage endpoint
      └── status.json → supervisor → EventService outbox → signed webhook
```

The MCP process never owns the agent process. Closing the MCP HTTP connection,
ending a Dots dialog, restarting the MCP service, or restarting ChatGPT does not
stop the supervisor.

### Supervisor guarantees

- Control and executor are separate systemd units and separate UIDs.
- The control supervisor never starts OpenCode. It writes a task spec; the
  worker runs under `jarvis-exec`.
- A file lock (`supervisor.lock`) prevents duplicate supervisors.
- Task state, worktree, logs, heartbeat, and metrics are persisted in SQLite
  (control) and per-task artifacts (worker-visible).
- SIGTERM/SIGINT: the control supervisor writes a cancel file; the worker
  terminates its own process group (SIGTERM, then SIGKILL after grace), writes
  `status.json`, and the control supervisor marks the task `interrupted`.
- If the control supervisor is killed, the worker continues independently; on
  restart the control supervisor reattaches from `started.json`/`heartbeat` or
  marks unknown state `interrupted`. It never auto-retries.
- Timeout: worker enforces the deadline, status `failed`, reason `timeout`.
- Memory overshoot: worker RSS monitor and the shared slice cgroup, status
  `failed`, reason `memory_limit`.
- Cancellation: MCP sets `cancel_requested`; control writes `cancel`; worker
  terminates the tree and records `cancelled`.
- A process that exits non-zero is `failed` with `exit_nonzero`; exit zero is
  `completed` with `exit_0`.
- Unknown outcome after a crash must be `interrupted`, never `completed`.

## 3. Isolation and resource budget

- Control service user: `jarvis-core`, never `jarvis`; no access to
  `/home/jarvis`, GitHub credentials, SSH keys, or user OpenCode auth.
- Executor service user: dedicated `jarvis-exec`, primary group
  `jarvis-worker`. It cannot traverse `/var/lib/jarvis-core` (0700), read
  SQLite, `secrets.key`, control env, OAuth control data, or control HOME.
- OpenCode runs under `jarvis-exec` with its own HOME and a minimal sanitized
  environment. It receives no `JARVIS_*` control secrets or GitHub/OpenAI tokens
  from the control service.
- Projects are restricted to `JARVIS_PROJECTS_ROOT`; the MCP accepts only a
  project **name**, never a path.
- Every task gets an isolated git worktree under `JARVIS_WORKTREES_ROOT`; the
  worktree and task directory are group-shared with `jarvis-worker` (2770).
  A worker's explicit pre-spawn admission deferral can reuse only that same
  run's control-recorded worktree, with matching Git registration, branch,
  exact base commit and a clean checkout. Existing or modified worktrees are
  not adopted, reset or removed, and unknown process outcomes are not retried.
- The **worker service** is a system unit and joins the system-level
  `jarvisworkers.slice`; that slice owns the one shared 2 CPU / 2 GiB budget.
  A slice with the same name under `systemctl --user` is a different cgroup
  hierarchy and does not share it. Stop the old user-manager executor before
  starting the system worker, and do not add a second 2G/200% limit to each
  worker service.
- Initial concurrency: 1 (`JARVIS_AGENT_MAX_CONCURRENCY`). Future increases
  share the same slice.
- Worker CPU affinity pins the child tree to at most two CPUs; worker RSS is
  sampled and the slice cgroup is the hard production boundary.
- The worker publishes a small cgroup-v2 snapshot beside its identity heartbeat:
  configured/current CPU and memory, OOM/throttle counters, and a UTC
  `measured_at` value. Control re-validates it and exposes it read-only as
  `worker_shared_usage`; missing or stale snapshots remain `unknown`/`stale`.
  Control cgroup values and per-run peaks are never used as shared evidence.
- The control supervisor has only a small control-plane budget and never runs
  OpenCode.
- Large logs remain on disk and are fetched in bounded chunks; they are never
  embedded in webhooks.

## 4. Task inputs

`start_agent_task` accepts:

| Field | Meaning |
| --- | --- |
| `project` | Allowlisted project name |
| `executor` | `opencode` |
| `model` | Exact allowed `provider/model` |
| `reasoning` | Optional OpenCode variant suffix |
| `prompt` | Technical specification, max 64 KiB |
| `timeout_seconds` | Bounded task timeout |
| `task_id` | Optional idempotency key; same input returns the same task |
| `branch` | Optional new branch name for the isolated worktree |
| `worktree` | Optional human label; the physical path is derived from task ID |
| `base_ref` | Existing local Git ref; retains the prior local-ref behavior |
| `expected_base_sha` | Optional exact commit SHA required before queueing |
| `remote_branch` | Optional exact branch name from configured `origin`; fetched before the SHA check |

`remote_branch` and `base_ref` are mutually exclusive. The current orchestration
form, `base_ref=refs/remotes/origin/<branch>`, also performs the same remote
fetch. Other explicit `base_ref` values remain local refs and do not trigger
network access. Remote fetch uses only the configured `origin`, the exact
`refs/heads/<branch>` source, no tags or
submodules, a 30-second timeout, and a temporary ref. The temporary ref is
promoted to `refs/remotes/origin/<branch>` only if it is a fast-forward. A
failed fetch or SHA check does not queue a task. The worktree is created later
from the confirmed full commit SHA, so fetch does not check out or modify the
project working tree. Older callers that use `base_ref` or the default local
`HEAD` keep their existing behavior.

The tool never accepts a path, shell command, SSH target, remote URL, refspec,
or arbitrary CLI flag.

## 5. MCP tools

Read-only:

- `list_agent_executors`
- `list_agent_models`
- `get_agent_task_status`
- `get_agent_task_result`
- `get_agent_task_log`
- `list_active_agent_tasks`
- `get_agent_limits`

Write:

- `start_agent_task`
- `sync_project`
- `cancel_agent_task`

`sync_project(project, branch)` uses the same project allowlist and maintenance
admission as task creation. It reports `before_sha`, `after_sha`, `result`, and
a fixed failure `reason`; it only updates the exact remote-tracking ref and
never checks out the project. Calls for the same project share a cross-process
lock with remote-base task creation.

`start_agent_task` returns immediately with `task_id`, `run_id`, and status
`queued`. Poll status or rely on native events.

## 6. Events

| Task status | Event |
| --- | --- |
| running | `task.started` |
| completed | `task.completed` |
| failed | `task.failed` |
| cancelled | `task.cancelled` |
| interrupted | `task.interrupted` |

Terminal payloads include stable `task_id`, `run_id`, `executor`, `provider`,
`subscription`, `model`, `reasoning`, `session_id`, `started_at`, `finished_at`,
`duration_ms`, `exit_code`, `result_available`, `stop_reason`, `usage`,
`resource_usage`, and `quota`. Large logs/results are not included.

`quota` is a versioned, additive payload extension:

```json
{
  "schema_version": 1,
  "scope": "workspace",
  "source": "opencode_usage_limits",
  "before": {
    "measured_at": "2026-12-04T12:00:00.000Z",
    "status": "observed",
    "provider": "opencode-go",
    "subscription": "OpenCode Go",
    "scope": "workspace",
    "windows": {
      "rolling_5h": {"status": "observed", "percent": 10, "percent_semantics": "used", "used_percent": 10, "remaining_percent": 90, "measured_at": "2026-12-04T12:00:00.000Z", "limited": false, "resets_at": "2026-12-04T15:36:54.000Z", "source_window": "rolling"},
      "weekly": {"status": "unknown", "percent": null, "percent_semantics": "unknown", "used_percent": null, "remaining_percent": null, "measured_at": null, "limited": null, "resets_at": null, "source_window": "weekly"},
      "monthly": {"status": "unknown", "percent": null, "percent_semantics": "unknown", "used_percent": null, "remaining_percent": null, "measured_at": null, "limited": null, "resets_at": null, "source_window": "monthly"}
    }
  },
  "after": null,
  "attribution": {
    "scope": "workspace",
    "shared": true,
    "personal": false,
    "status": "not_attributable",
    "reasons": ["workspace_shared_quota", "shared_delta_not_personal"]
  }
}
```

- `task.started` carries `before` (and `after: null`); every terminal event
  carries `before` and `after`, even when the after observation is unknown.
- `measured_at` is UTC and is recorded when the worker receives each existing
  usage response. No additional provider calls are made for events.
- `percent` сохраняет значение провайдера. [Контракт Go](https://opencode.ai/docs/console/go/#usage)
  определяет его как использованный процент. [Код OpenCode v2.4.4](https://github.com/anomalyco/opencode/blob/5b84793faccfc258d866080ae3d9bdc3586c6ae9/packages/core/src/usage-limits.ts#L169-L187)
  переносит это значение в CLI-снимок `go` без изменения. Для известных форматов
  `used_percent` и `remaining_percent` дополняют сырое значение. Для старых
  неподтверждённых форматов и некорректных значений оба поля равны `null`.
- `providers[].latest_quota` в `get_agent_limits` использует тот же нормализованный
  формат, что и события. Прежнее `latest_observed` сохраняет совместимость.
- Missing windows, failed/timeout observations and interrupted runs use `null`
  plus an explicit status, never `0`.
- The three windows are `rolling_5h`, `weekly`, and `monthly`. `resets_at` is a
  UTC ISO-8601 timestamp.
- Snapshots are workspace-shared. A before/after delta is never attributed to
  an agent: overlaps, window resets or unknown observations are called out in
  `attribution.reasons`, and even a serial run is not proof of individual usage.
- Raw responses, workspace IDs/URLs, tokens, budgets, CLI errors and webhook
  subscription secrets are kept out of event payloads. The raw usage response
  remains only in local `metrics_json` for diagnostics.

Delivery remains the existing MCP Events webhook outbox: idempotent event IDs,
retry/backoff, restart recovery, subscription TTL, and no polling fallback.

## 7. Metrics

SQLite `agent_tasks.metrics_json` is the source of truth for local runs:

- provider, subscription, exact model;
- requested reasoning (actual reasoning is `unknown` unless the CLI exposes it);
- task/run/session IDs;
- UTC start/finish, duration, active time;
- streaming parse of the entire JSONL (summary text bounded, metrics not
  truncated), then corrected from `session export --sanitize` when available;
- cache read and cache write tokens as separate fields;
- provider usage limits before/after and their raw reset timestamps;
- requested model/reasoning and actual provider/model/variant from session export;
  mismatches are recorded as `model_mismatch`, never hidden;
- CPU peak, RSS peak, disk usage;
- exit code, stop reason, attempts/retries;
- provider limit status (per provider, never merged).

Missing values are `null` with the key listed in `unknown_metrics`; they are
never silently replaced with zero.

## 8. Adding another executor

Implement the same supervisor contract:

1. Build a fixed argv/env from validated task fields.
2. Run with `start_new_session=True` and sanitized environment.
3. Write stdout/stderr to the task artifact directory.
4. Never accept arbitrary commands or paths from MCP.
5. Report a stable session identifier and structured metrics if available.
6. Map exit/kill/timeout to a stop reason and terminal status.
7. Use the same AgentRepository/outbox so events and recovery stay identical.

Future adapters: Codex CLI, Antigravity via an officially supported automation
interface, Alibaba Model Studio API, and others. Each must be checked against its
provider terms; no modified clients, quota bypasses, or hidden provider
substitution.

### Antigravity CLI (отдельный opt-in)

Antigravity использует ту же изолированную очередь, рабочие деревья, общий
`jarvisworkers.slice`, отмену и события, что OpenCode. По умолчанию исполнитель
выключен. Оператор указывает доступный worker абсолютный путь к той же
проверенной сборке CLI. Допустим администраторский однофайловый read-only bind
mount (например, `/opt/jarvis-tools/agy`), не копия и не изменение исходной
установки. После замены inode исходного файла обновляйте mount только после
завершения активных задач и повторной проверки новой сборки. Worker отключает
самообновление CLI только в своём окружении. Не подключайте сторонние обёртки
и не переносите credential store другой учётной записи.

- На control/supervisor явно задать `JARVIS_AGY_BIN` и
  `JARVIS_AGY_ALLOWED_MODELS` (список `antigravity/<точный-slug>` через запятую).
  Worker также независимо настраивается на тот же `JARVIS_AGY_BIN` и отдельный
  `JARVIS_AGY_HOME`, отличный от HOME OpenCode.
- Выполнить штатный первичный вход для обычного Google-аккаунта от имени
  изолированного пользователя в его профиле. До этого наличие CLI и каталога
  не подтверждают авторизацию. Не включать API key, ADC или платный fallback.
  В settings.json профиля Antigravity явно установить `useG1Credits: false`,
  не задавать альтернативный `modelProvider`. Флаг отключения кредитов
  передаётся также на сеанс. Не использовать обход разрешений. При необходимости
  оператор отдельно задаёт узкие правила разрешённых инструментов для профиля.
- Перед запуском worker выполняет штатный `agy models` с тем же HOME, в общем
  бюджетном контуре. Допускается только наблюдавшийся slug из allowlist. В
  `start_agent_task` передать `executor="antigravity"`; reasoning выбирается
  через точный slug, например фактически присутствующий вариант `-medium`.
  Если параметр reasoning передан отдельно, он должен совпадать с вариантом
  slug; фактическое reasoning остаётся unknown без поля протокола.
- Запуск использует изолированный `--sandbox`, проверяемый режим
  `accept-edits` без автоматического одобрения терминальных команд,
  `--output-format stream-json` и закрытый stdin. Полные worker-логи локальны:
  MCP не выдаёт сырые stderr и исходные JSONL записи Antigravity. Нормализованные
  результаты, идентификатор сессии, токены (если представлены CLI) и ресурсные
  метрики остаются доступны. Журнал таблицы заполняет оркестратор.
- Worker выполняет штатную `agy usage --output-format text` (agy 1.5.22+) перед агентом и
  после него в том же изолированном профиле, с ограничением времени и вывода.
  В статусе и результате задачи см. `metrics.provider_quota`; вебхуки
  `task.started` и терминальные события содержат `provider_quota`. Замеры
  `before` / `after` разделены по группам Gemini и Claude/GPT и окнам 5 часов
  / неделя. Если формат не опознан или команда не выполнена, замер `unknown`;
  `null` означает, что замер не производился. Сырые диагностические сообщения
  не публикуются. Это общая квота группы аккаунта, не расход запуска, модельный
  лимит, тариф или списание. Поля OpenCode не используются для этих данных.
  Проба получает тот же частный TMPDIR, что и агент, запускается из HOME
  вне проектных skills, принимает цветной вывод без CSI-последовательностей
  и ограничена пятью секундами и 4 КиБ. Используется подкоманда, а не
  модельный промпт; выключенные slash-команды не влияют. Google документирует
  также `--json`, но не схему полей: используем наблюдавшиеся табличные строки,
  а незнакомый формат остаётся `unknown`, без попыток запустить модель.
  Успешный замер в контексте установленной службы этой правкой не
  подтверждён: локальные тесты проверяют контракт, не внешний CLI.
  После установки проверяйте каталог, авторизацию и совместный smoke с
  OpenCode под общей памятью/CPU. Не увеличивайте лимиты ради приёмки.

#### Headless: заранее одобренные операции

- Доверие каталогу не разрешает команды. CLI читает `trustedWorkspaces`
  из `~/.gemini/antigravity-cli/settings.json`. Оператор задаёт только
  проверенные операции в `permissions.allow`, не трогая приоритетные
  `deny` и `ask`. На POSIX правило команды без выражения сопоставляет
  префикс токенов, не всю строку. Не разрешайте `git` целиком, новые
  оболочки, произвольные скрипты или доступ за пределы worktree. Не включайте
  `auto`: в версиях с 1.5.14 режим может разрешать чтение вне workspace.
- Для очереди с заранее известными task ID оператор может заранее выбрать
  доверие **точным абсолютным путям** выделенных worktree в CLI-настройке.
  Не доверяйте всему родительскому каталогу. После согласования включите
  `JARVIS_AGY_REQUIRE_TRUSTED_WORKTREE=1`. Worker не записывает доверие за
  владельца и возвращает `antigravity_workspace_untrusted` до запуска модели,
  если точного пути нет в списке. Доверенный родитель или небезопасный
  режим подтверждений возвращают `antigravity_policy_unverified`.
  Это read-only предпусковая проверка заранее одобренных путей, а не
  автономное доверие каждому новому уникальному task ID. Без подготовленного
  точного пути операторское участие остаётся необходимым. В ссылках ниже
  документирован список путей в settings.json, но не способ scoped
  headless-доверия новым путям без изменения этого списка; не используйте
  непроверенный флаг или доверие родителю вместо него. Один узкий вариант
  для согласования — заранее выделять группу task ID и одобрять только их
  точные пути. Запрос доверия видели в agy 1.5.24; действие нового профиля на
  этой сборке надо подтвердить вне production.
- Начните с чтения и редактирования внутри worktree штатными инструментами
  без shell. Для нужной безопасной команды согласуйте с владельцем узкое
  правило. На изолированном тестовом worker с agy 1.5.24 приёмка требует:
  одобренный точный путь запускается без запроса доверия, безопасная одобренная
  команда исполняется, явно запрещённая команда остаётся заблокирована,
  неутверждённый новый путь не запускает модель и /usage даёт подтверждённый
  замер. Это не проверялось на panel. Не ослабляйте изоляцию, если Git или
  тест требуют доступа к общей метаинформации worktree;
  проверку и публикацию можно выполнить отдельно разрешённым способом.
- В `metrics.provider_outcome` результат процесса отделён от результата
  работы: `response_present` — есть ли финальный текст, `worktree` —
  наблюдались ли изменения относительно первоначального чистого дерева
  (`changes_present`, `no_changes` или `unknown`). Diff не доказывает
  корректность, а чистое дерево нормально для задачи только на ответ.
  Для Antigravity `start_agent_task` принимает `expected_result`:
  `auto` сохраняет старое поведение; `response` требует итоговый ответ;
  `worktree_changes` требует наблюдаемый Git-патч (изменённое дерево
  коммита, staged или tracked diff). Новые файлы надо добавить в индекс;
  один untracked файл, текст/обещание при чистом дереве или не наблюдаемом
  патче условия разработки не выполняют. Это техническая доставка, не
  оценка реализации. Для повторного Neon C3 укажите `worktree_changes`.
  Пустая сессия при наблюдаемом чистом дереве классифицируется как
  `antigravity_no_delivery`; если дерево нельзя проверить, как
  `antigravity_delivery_unverified`. Подтверждённый отказ завершает задачу
  ошибкой даже при `exit_code=0`: при наличии изменений правки сохраняются
  для ревью, а причина получает суффикс `_partial`. Просмотр дерева
  не использует настройки Git проекта, hooks или пользовательские фильтры;
  заменённая, перенаправленная или недоступная метаинформация даёт `unknown`.
  Санитизированная сводка доступна в MCP и терминальных вебхуках, без
  текстов команд, сырой диагностики и путей файлов.

Документация провайдера:
[headless](https://antigravity.google/docs/cli/headless/),
[авторизация](https://antigravity.google/docs/cli/install/),
[просмотр квот](https://antigravity.google/docs/cli/commands/usage/).

Разрешения и доверие: [CLI permissions](https://antigravity.google/docs/permissions/?tab=cli),
[CLI settings](https://antigravity.google/docs/cli-settings/).

#### Экспериментальный пул Antigravity

По умолчанию выключен. Для пилота `JARVIS_AGY_POOL_SIZE=2` в обоих env
(control и worker) включает зарезервированные пути `<worktrees-root>/.antigravity-slots/slot-1` и
`slot-2` (в дальнейшем до трёх). В профиль отдельного `jarvis-exec` оператор
один раз добавляет **только точные пути слотов** в штатный `trustedWorkspaces`.
Worker не меняет профиль; точное доверие обязательно для pooled CWD, а режим
и правила команд остаются прежними. Требуется явный полный
`expected_base_sha` из истории `refs/remotes/origin/DEV` разрешённого проекта:
это допускает повтор сравнения на старом точном SHA, но не произвольный форк.
Суммарные лимиты cgroup и правила платных квот не меняются. Текущий режим
панели с несколькими lanes не совместим с этим пилотом; не переключайте
установленную конфигурацию автоматически.

Перед первым запуском оператор от root подготавливает только родительский
`<worktrees-root>/.antigravity-slots`: владелец пользователя supervisor,
группа существующего корня worktree, точный режим `2750`. Например, для
стандартных путей и пользователей, если каталога ещё нет:

```sh
install -d -o jarvis-core -g jarvis-worker -m 2750 /var/lib/jarvis-worker/worktrees/.antigravity-slots
```

Если каталог уже есть (в том числе пустой остаток неудачного запуска v0.2.13),
сначала проверьте `stat`: это должен быть реальный каталог, не symlink, под
ожидаемым корнем, с владельцем `jarvis-core:jarvis-worker`. Только после этого,
если не хватает setgid, оператор выставляет `chmod 2750` на самом родителе,
без рекурсии. Не создавайте `slot-1`/`slot-2` заранее и не меняйте уже
существующие checkout/lease. Supervisor не меняет режимы и не требует
отключать `RestrictSUIDSGID`: Git получает дочерний umask `0007`,
а каталог checkout наследует группу и setgid от подготовленного родителя.

Свежая задача получает новый Git worktree. Перед повторным использованием пути
супервизор сверяет завершённый task/run, финальный отчёт worker и исходную
идентичность каталога. Предыдущий checkout с незакоммиченными и untracked
файлами перемещается штатным `git worktree move` в
`<worktrees-root>/<task_id>`, за пределы доверенного пути. Входные файлы задачи
и логи остаются в собственной папке. Неопознанный буфер, повреждённый lease,
неподтверждённое завершение, коллизия пути или сбой на шаге перемещения
блокируют его повторное использование; автоматического удаления нет.
Архивы занимают место; удаление оставлено оператору.

- Каждая новая задача — отдельный headless `-p`, без `-c`, `--continue`
  или `--conversation`. По документации agy это новая stateless-сессия, хотя
  сохранённая история и другие настройки могут быть привязаны к CWD. Новый
  conversation ID сам по себе не доказывает изоляцию контекста.
- Для восстановления сохранён исходный conversation ID, как и checkout /
  логи исходной задачи. Документированный `--conversation <точный ID>`
  не разрешён на обычном пути запуска и не проверен для 1.5.24 в оригинальном
  CWD после архивации. Не подставляйте сохранённый ID в новую задачу.
  Если нужен живой resume, сначала проверьте его на исходной задаче в
  её точном восстановленном CWD без запуска другого пользователя и без
  переноса профиля. Автоматический MCP-resume пока не предоставляется.
- Два сохранённых пути **не означают** два параллельных запуска: pilot с
  несколькими local lanes отвергается настройками и control, и worker;
  mixed-бенчмарк OpenCode + agy в этом режиме невозможен. Перед любой задачей
  (включая OpenCode) и при освобождении слота daemon должен быть единственным
  PID точной системной worker cgroup без дочерних cgroup. Проверяются
  read-only cgroup v2 и отсутствие видимых writable CGROUP mounts,
  `NoNewPrivileges` и отсутствие capabilities. PGID и cwd не доказательства.
  Неумение проверить гарантию или наличие оставшегося процесса оставляют
  артефакты на месте и блокируют новые задачи в режиме pilot, без cleanup.
  Общий UID и доверие пути **не** дают изоляции файлов. Для параллельности
  требуется отдельная согласованная per-run изоляция. Локальные тесты
  проверяют lease, отсутствие старых файлов, точный SHA и отсутствие resume flags.
- До активации пилота в service-context agy 1.5.24 проверьте: штатная узкая
  разрешённая операция выполняется без подтверждения, явный deny остаётся,
  shell/file tools не читают harmless canary соседнего слота, повторный CWD
  не переносит synthetic nonce из предшествующего диалога, точное доверие
  сохраняется после перезапуска службы и отдельно после планового reboot,
  /usage возвращает наблюдение, кредиты выключены до/после, отмена и ошибка
  дают ровно одно терминальное событие на run_id. Не ослабляйте изоляцию
  ради теста: Linux sandbox может зависеть от namespaces, ограниченных
  текущим systemd unit. Если штатная изоляция недоступна, параллельность
  не включать; нужен отдельный согласованный дизайн per-slot OS isolation.

См. [headless и явный resume](https://antigravity.google/docs/cli/headless/),
[привязка истории к workspace](https://antigravity.google/docs/cli/conversations/),
[terminal sandbox](https://antigravity.google/docs/cli/sandbox/),
[systemd ProtectControlGroups](https://www.freedesktop.org/software/systemd/man/latest/systemd.exec.html),
[Linux cgroup v2](https://docs.kernel.org/admin-guide/cgroup-v2.html).
