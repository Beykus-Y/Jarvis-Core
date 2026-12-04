# Подготовка обновления Jarvis Core без SSH

## Контракт `prepare_update`

`prepare_update(commit)` принимает полный lowercase SHA-40 и читает только
`<sys.prefix>/share/jarvis-core/release-manifest.json` (до 16 KiB). Путь,
URL или источник от вызывающего не принимаются. Manifest — внешний sidecar,
не включённый в wheel, поэтому hash wheel не образует циклической зависимости.
JSON должен быть canonical UTF-8: ключи отсортированы, разделители `,` и `:` без
пробелов, без завершающего перевода строки. Неизвестные/лишние поля запрещены.

```json
{"artifact":{"id":"jarvis_core-0.3.0-py3-none-any.whl","sha256":"<SHA256>"},"attestations":{"backup_rollback_plan":"documented","ci":{"conclusion":"success","run_id":123},"schema_migration":{"fixture_result":"passed","from":4,"to":5}},"commit":"<SHA-40>","repository":"Beykus-Y/Jarvis-Core","schema_version":1}
```

CI job проверяет точный checkout SHA, lint, формат, тесты и собирает wheel. Затем
вычисляет wheel SHA-256, создаёт внешний manifest и smoke-тестирует установку
именно собранного wheel в чистом venv. Sidecar и wheel выдаются как ручной
скачиваемый Actions artifact с ограниченным сроком хранения. Workflow имеет
только `contents: read`, не использует secrets и не запускает deploy. Для fork
PR artifact job отключён. Это позволяет воспроизвести сборку, но **не является
само по себе независимым доверием к CI**.

Manifest — декларация сборщика, а не подпись. `prepare_update` валидирует лишь
форму, canonical encoding, лимиты и SHA запроса; показывает сведения в
`declared`, а CI и wheel integrity помечает `not_independently_verified`.
Внешний release runner/оператор должен независимо получить из GitHub API run
по `run_id`, сверить repository, workflow, event/ref и `head_sha` с exact commit,
проверить conclusion и каждый обязательный job (включая матрицу тестов,
package-candidate и wheel smoke), а затем скачать артефакт и пересчитать SHA-256
wheel. Одного `conclusion` из JSON недостаточно. Проверка должна закрыть также
schema migration fixture и подготовленный backup/rollback plan. Пока нет
независимого проверяющего интерфейса, эти факты остаются pending/unknown.

Подписанный approval ticket хранится отдельно от manifest. Owner сверяет ticket
с repository, точным commit и wheel SHA; ticket одноразовый, истекающий,
аудируемый и может быть отозван до переключения. Наличие ticket не доказывает
готовность target. Отсутствующий/невалидный manifest, неподтверждённый SHA,
CI/job mismatch, неверный wheel digest, отсутствие owner approval либо любое
unknown по обязательному precondition означает **fail closed: update запрещён**.

## Разделение ответственности и acceptance для будущего updater

MCP `prepare_update` остаётся read-only: не скачивает и не собирает, не вызывает
системные команды, не повышает привилегии, не меняет config/services/database и
не делает update. `apply` постоянно `implemented=false` и `automatic=false` в
этой реализации. Следующий этап — отдельный updater с отдельным интерфейсом
status/outbox и durable update events; MCP не получает полномочий обновлять
хост. Внешнее ручное одобрение и hard CI gate обязательны до вызова updater.

До переключения updater обязан:

1. Повторно независимо проверить точный SHA, обязательные CI jobs, artifact hash
   и отдельный owner approval ticket.
2. Записать durable drain event, закрыть приём новой работы и дождаться
   подтверждённого `active=0`; потерянное/неоднозначное состояние блокирует ход.
3. Создать и проверить согласованный backup SQLite вместе с соответствующими
   ключами и конфигурацией. Секреты не печатать и не включать в обычные логи.
4. Выполнить один контролируемый atomic switch, затем проверить здоровье трёх
   служб, целостность/схему БД и MCP. Update events должны фиксировать запрос,
   drain, backup, switch, проверки и итог с точной версией.
5. Разрешать автоматический rollback только пока запись удерживается запрещённой
   и подтверждено, что после switch не было ни одной записи. Если запись началась
   либо её отсутствие неизвестно, не восстанавливать старую БД поверх новых
   данных: остановиться и восстанавливаться вперёд.

Это acceptance-контракт для отдельного updater, а не реализованная здесь
операционная возможность. Любой неуспех/unknown в drain, backup, switch,
проверках служб/БД/MCP или журнале событий оставляет систему закрытой и требует
ручного разбора. Никакого автоматического deploy workflow здесь нет.

## SQLite migration и rollback

Текущая миграция v4→v5 транзакционно добавляет `base_ref` и `base_sha` в
`agent_tasks`. Fixture test не доказывает состояние production database.
В `deploy/UPGRADE-0.2.md` описан исторический rc2 (v3→v4), не текущая операция.
Для v4→v5 down-migration нет. Backup должен включать согласованную SQLite и
парные секреты/config; его существование и пригодность этим инструментом не
наблюдаются. Возврат старой БД разрешён лишь до первой post-cutover записи и
при сохранённом write lock/drain. После появления записи или при unknown
состоянии rollback запрещён — сохранить live data и восстанавливаться вперёд.
