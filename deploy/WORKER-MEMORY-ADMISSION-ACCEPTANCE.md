# Приёмка memory admission для isolated worker

Статус: **план сценария, не выполненный acceptance**. Не подключать и не запускать
этот сценарий, пока отдельный точный source SHA не содержит связку supervisor →
reservation → worker → проверка ресурсов перед provider spawn.

## Почему сейчас нельзя запускать

- Основание этой ветки — DEV `67aac69afdcb14815457ce43dc9ceae5cc04100f`.
- На момент подготовки #39 (`16279279e08d17c2abdbe7e87668b31abd156bc2`) описывает
  тестируемый reservation protocol. Описание #39 прямо говорит, что runtime wiring
  отсутствует: supervisor ещё не ожидает reservation до claim, worker не
  подтверждает/recheck cgroup перед spawn, а cancellation/expiry lifecycle не
  отозван. Поэтому из его фикстур пока нельзя доказать admission или отсутствие
  provider-start.
- Существующая `accept_worker_concurrency_systemd.py` проверяет concurrency и общий
  cgroup, но не memory admission, очередь supervisor или reservation lifecycle.
  Старый workflow не изменён и его зелёный результат не будет считаться этой
  приёмкой.

## Безопасная среда

Сценарий допускается только в отдельном disposable GitHub-hosted Ubuntu 22.04
runner с активным systemd и cgroup v2. Запрещено запускать его на panel,
production, developer host или машине с живым worker.

- Использовать system scope и точный cgroup path `/jarvisworkers.slice`, а не
  одноимённый user slice.
- Сохранить один общий root budget: `cpu.max=200000 100000`,
  `memory.max=2147483648` (`MemoryMax=2G`). Не добавлять лимит на task, lane,
  worker unit или fake provider; не менять общий предел.
- Запускать только локальный fake OpenCode без моделей, сетевых вызовов и
  credentials. Он создаёт start marker при входе в `run`; отсутствие marker —
  проверяемое доказательство, что provider не запускался.
- Не выделять и не удерживать память ради давления; не менять `memory.max`, не
  вызывать OOM и не убивать процессы ядром.
- Моделировать давление через детерминированный injected measurement/helper
  seam reservation policy: fixture возвращает sample «reserve ниже порога», затем
  «reserve восстановлен». Sample синтетический и явно маркируется как такой; он
  не подменяет чтение настоящего cgroup в production.
- Runner должен быть защищён от параллельного запуска другого fixture, который
  создаёт ту же фиксированную system slice. Новый job должен сериализоваться с
  существующим `Worker concurrency systemd acceptance`; прежний gate и его
  assertions не менять.

## Сценарии и ожидаемые доказательства

| Сценарий | Действие fixture | Условия приёмки |
| --- | --- | --- |
| Общая cgroup и неизменный budget | Запустить supervisor, worker и fake OpenCode под system slice; проверить `/proc/<pid>/cgroup`, `cpu.max`, `memory.max` | Все процессы находятся под `/jarvisworkers.slice`; один бюджет 200% CPU / 2 GiB; per-task slice/лимит не создан |
| Admission закрыт давлением | При активной fake задаче установить синтетический reserve ниже порога; отправить следующую задачу через интегрированный runtime path | Новая задача остаётся `queued`; нет worker claim, `started.json`, fake `run` marker или `task.started`; provider attempts не расходуются |
| Открытие после освобождения | Поднять только синтетический sample до безопасного значения | Текущая reservation подтверждается; задача claim/start только после проверки ресурса; одновременно не больше configured concurrency |
| 30-секундный start deadline | Использовать injected monotonic clock: держать задачу queued почти 30 секунд, затем освободить резерв | Ожидание admission не превращается в `worker_unavailable`; до разрешённого spawn не создан start deadline для worker; после освобождения задача стартует один раз |
| Expiry / revoke / stale acknowledgement | Истечь или отозвать reservation по fake clock, затем доставить запоздалый ack/старый spec и освободить резерв | Старый run/nonce/generation не claim-ится и не пишет start marker; новая reservation не наследует stale evidence |
| Одно место и default | Прогнать с `max_concurrency=1` и без явного значения; затем с несколькими местами для сценариев выше | Default остаётся 1; reservation protocol не меняет legacy one-slot admission (`reservation_required(1) == false`); serial очередь и существующий путь сохранены |
| Негативные границы | Пробовать stale, mismatched, expired и over-budget reservation; запрашивать выше допустимого cap | Отказ до claim/provider spawn; нет автоматического retry или ошибочного старта |

Для синтетического clock/resource seam нужны assertions и для состояния задачи, и
для независимого fake-provider marker. Одной проверки reservation JSON недостаточно.
Отчёт должен помечать измерение available reserve как synthetic; реальные
`memory.current`/`memory.max` runner показываются отдельно, но не трактуются как
production headroom.

## Подключение к CI после появления runtime hook

1. Владелец runtime-интеграции сообщает точный source SHA и имя поддержанного
   fixture seam. Перед запуском сверить, что supervisor ждёт reservation до claim,
   worker проверяет актуальную reservation и memory condition непосредственно перед
   spawn, а revoke/expiry исключают stale spec.
2. Добавить отдельный acceptance script/workflow/job, не изменяя проверки старого
   `worker-concurrency-systemd` gate. Если нужен тот же `/jarvisworkers.slice`,
   выполнять сценарии последовательно в одном job либо явно сериализовать jobs.
3. Создать только временные unit/files в disposable runner и гарантировать cleanup
   в `finally`; guard должен завершить сценарий до записи в `/run/systemd/system`,
   если runner не пустой/не изолированный.
4. Сохранить артефакт с exact SHA, run ID, fake-provider start markers, task state /
   reservation transitions, cgroup membership и фиксированными budget values.
   Не сохранять env, secrets или реальные provider payloads.
5. Не менять `JARVIS_AGENT_MAX_CONCURRENCY` default 1, системный hard budget,
   service permissions или production settings в рамках acceptance.

До выполнения этих prerequisites эта ветка подтверждает только design/test matrix;
она не доказывает работу memory admission и не разрешает повышать concurrency.

## Исполняемый scaffold (без runtime integration)

`.github/scripts/worker_memory_admission_fixture.py` предоставляет адаптерные
утилиты для будущего isolated acceptance: `SyntheticReserve` моделирует запас
памяти числами без выделения RAM; `wait_for_release` принимает injected clock и
ограничен таймаутом; `evidence_from_markers` читает те же `claimed`,
`started.json`, `active/<id>` и `active/<id>.child`, что и существующий fake
OpenCode runner. Перед provider запуском будущий integration должен собрать
состояние runtime в `AdmissionEvidence` и вызвать
`assert_queued_without_provider_spawn`; после истечения/revoke старой reservation
использовать `assert_stale_reservation_did_not_spawn`.

Standalone contract tests (без systemd, provider, сети или изменения памяти):

```sh
python -m unittest discover -s .github/scripts -p 'test_worker_memory_admission_fixture.py'
```

Они подтверждают только сам helper и marker contract. Пока #39 не предоставляет
runtime adapter, они не доказывают реальную постановку в очередь, отсутствие
spawn, cgroup headroom или корректность stale-ack lifecycle. Integrated
acceptance намеренно не запускался.

Refs #8; complementary to (not a duplicate of) draft #39.
