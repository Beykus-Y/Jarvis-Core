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

## Карта bootstrap и доставки

Это карта границ текущего кода, не инструкция для действий на production host.
Первую установку trusted updater всё ещё должен сделать администратор через
уже доверенный локальный канал: установить updater, его закреплённый public key,
фиксированную конфигурацию и ограниченный read-only credential. Процедура
безопасной первичной установки здесь не автоматизирована.

| Этап | Что уже есть | Чего ещё нет |
| --- | --- | --- |
| Кандидат | Workflow `CI` проверяет exact source SHA, lint/format/tests; `package-candidate` собирает wheel-кандидат и отдельно `release/` tar.zst с приложением, offline runtime wheelhouse и CPython 3.12 venv. Отдельный workflow artifact содержит tar.zst и unsigned candidate evidence, хранится 14 дней. | Ни wheel, ни unsigned bundle evidence не являются финальным подписанным release. CI не подписывает и не применяет пакет. |
| Inbox staging | `src/jarvis_core/release_inbox.py` задаёт read-only protocol и fixture-tested staging: проверяет owner ticket, exact run/attempt, все три успешных jobs, artifact id/name/digest/expiry, bounded ZIP, wheel digest и подпись manifest; затем атомарно публикует закрытый stage directory. | Сетевой Actions adapter, credential provider и подпись/approval issuer не подключены к host. |
| Approval | Подписанный одноразовый ticket в verifier привязывается к repository, exact commit, manifest digest и artifact digest. В apply adapter approval проверяется отдельно от CI. | Ticket issuer и однозначный UX одного owner-подтверждения ещё не подключены к доставке. Поля manifest или зелёный CI не считаются approval. |
| Применение | В #17 есть отдельный fixed-target adapter и maintenance/health/rollback контракты; он отключён по умолчанию и не доступен MCP/worker. Inbox staging не запускает и не применяет wheel. | Отдельный owner apply ticket остаётся обязательным. Тесты работают на fixture/fake target; adapter ожидает подписанный `tar.zst`, systemd и доверенную установку. Доказанного host apply, host health/rollback и disposable VM acceptance в этом кодовом пути пока нет. |

### Candidate artifact и финальное одобрение

`ReleaseInbox` сначала проверяет исходный Actions artifact, owner ticket и точные
run/attempt/jobs, сохраняя его `release-manifest.json` неизменным в `inbox-*`.
Кандидатная sidecar декларация (включая `ci.conclusion=unknown`) не является
подтверждённым release manifest. Для strict verifier staging требуется отдельная
`publish_owner_finalization`: owner подписывает финальный manifest, отдельный
apply approval ticket и binding, связывающий оба с digest исходного артефакта,
SHA, run и attempt. В тесте эти документы подписаны временным fixture key;
автоматической подписи, реального owner ticket или разрешения на apply нет.
Поддерживаемая цель именно этого fixture build: GitHub-hosted Ubuntu 24.04,
x86_64, CPython 3.12 (`cp312`, `cpython-312-x86_64-linux-gnu`) с командой
`python3.12` в `PATH`. Offline bundle содержит hash-pinned wheelhouse,
установленный site-packages и wrappers, которые требуют CPython 3.12 на целевой
машине. Это проверенный build/test target, а не утверждение о
совместимости с panel host. Runtime lock отражает зависимости из
`pyproject.toml`, закрепляет версии и hashes; build-tools lock отдельно
закрепляет wheel builder и zstd encoder. Оба lock-файла были сгенерированы
`uv 0.13.9` для Ubuntu 24.04 x86_64 / Python 3.12 и проверяются pip с
`--require-hashes --only-binary=:all:`.

Package job создаёт новый чистый target venv и устанавливает runtime lock и
wheel приложения только через `pip install --no-index --require-hashes` из
bundle wheelhouse. Затем проверяет import, CLI, `pip check`, целевой ABI, и
повторную byte-for-byte сборку tar.zst с нормализованными путями, владельцем,
mtime и порядком записей. Tar имеет формат, ожидаемый `ZstdReleaseInstaller`:
корень `release/`, `.venv/bin/python`, `.venv/bin/jarvis-core` и
`src/jarvis_core/__init__.py`; в него включены wheelhouse и runtime lock для
offline воспроизведения установки. External `candidate-evidence.json`
содержит measured hash bundle и указывает `workflow_run.conclusion=unknown`;
он не заменяет signed ReleaseVerifier manifest или owner approval ticket.
Текущий wheel-only inbox не подключён к этому новому Actions artifact, и
owner-signing/staging этого tar.zst остаётся отдельным шагом. Никакие ключи,
credentials, panel host или deploy в package workflow не задействуются.
Новая job `bundle-install-acceptance` после `package-candidate` скачивает
именно опубликованный tar.zst этого же CI run, сверяет commit/run/attempt и
SHA-256 из candidate evidence, затем во временном root проходит через
`ReleaseVerifier` и `ZstdReleaseInstaller` и запускает установленный CLI.
Ed25519-ключ и CI-ответ для этого теста создаются как ephemeral fixtures;
проверка доказывает формат/хеш/подпись/установку/запуск распакованного bundle,
но не является owner approval или независимой CI-аттестацией релиза.
| Итоговое событие | Runtime знает нативный `update.terminal` и стабильный `eventId`; доставка умеет дедупликацию с оговорённым at-least-once crash window. #15 пишет immutable записи как `root:jarvis-control 0440` в `root:jarvis-control 0750`; reader #17 требует ту же выделенную группу и только чтение. | UID/GID/mode контракт согласован кодом и fixture-тестами; предыдущие GitHub-hosted systemd attempts на #17 завершались ошибкой, новый exact-head run должен подтвердить combined результат. На host права не менялись. |

Для будущих обновлений узкий SSH-free транспорт может быть private release
inbox с read-only credential, ограниченным только чтением нужного private
release/repository. Он должен выдавать только подписанный manifest, его
подпись, approval ticket с отдельной подписью и точные байты артефакта.
Updater сверяет подписанный payload и digest локально до drain. Credential
хранится только в root-owned файле updater, недоступен `jarvis-exec`, MCP и
workflow; никаких credentials или signing secrets в GitHub workflow/logs.
Канал должен быть исходящим pull с фиксированного endpoint: входящий root HTTP,
remote command и caller-supplied URL/path не нужны. GitHub документирует
Actions:read для private artifact API и redirect `302` на временный download URL
(срок около минуты), но это не задаёт безопасный allowlist blob host
([официальная документация](https://docs.github.com/en/rest/actions/artifacts)).
Поэтому `release_inbox.py` пока оставляет transport интерфейсом: в нём нет
HTTP/redirect-кода и он не принимает URL или token. Fake transport проверяет
порядок вызовов, metadata, bounded ZIP и staging. Ни host adapter, ни его
credential, ни approval issuer сейчас не подключены. До появления этого канала
передача остаётся ручной и сама по себе не является SSH-free обновлением.

Desired approval — одно явное owner-подтверждение точной пары SHA-40 и
SHA-256 артефакта, независимое от CI и действительное только для одного
истечения/применения. После первой доверенной установки это подтверждение
может разрешать проверенному локальному updater забрать пакет из inbox;
после него updater обязан выполнить hard CI gate, drain, проверенный backup,
fenced health и rollback-критерии ниже. Эта схема описывает целевое разделение
bootstrap, transport, approval и apply, но не объявляет их end-to-end путём.

Подписанный approval ticket хранится отдельно от manifest. Owner сверяет ticket
с repository, точным commit и wheel SHA; ticket одноразовый, истекающий,
аудируемый и может быть отозван до переключения. Наличие ticket не доказывает
готовность target. Отсутствующий/невалидный manifest, неподтверждённый SHA,
CI/job mismatch, неверный wheel digest, отсутствие owner approval либо любое
unknown по обязательному precondition означает **fail closed: update запрещён**.

## Offline owner handoff (stacked follow-up)

`deploy/updater/offline_owner_handoff.py <candidate-id>` is an offline owner
operation for a candidate already present in the sealed
`~/.local/share/jarvis-core-owner/artifact-inbox` directory. It prints the
exact repository, commit, artifact SHA-256, CI
run/attempt, and artifact ID; the owner re-enters commit and digest and types
`APPROVE <commit> <wheel-sha256> CI <run-id>/<attempt>`. The command uses the
existing pinned Ed25519 public key and its matching private key from the
owner workstation's fixed `~/.config/jarvis-core-owner/` directory (private
key mode 0400; the public key must match the trust anchor already pinned for
the host verifier). It creates the final manifest, a separate 24-hour
approval, and signed
candidate binding through `ReleaseInbox.publish_owner_finalization`. The
approval ID is stable for this candidate, so the sealed `release-<id>` stage
cannot be finalized twice in the same staging root. Wrong re-entry, an unsafe
file, a key mismatch, or an existing stage fails closed.

This step is local signing and staging only. The owner must independently
confirm that the named run and required jobs succeeded. The strict
`deploy/updater/update_runner.py <stage-id>` verifier still checks the real
GitHub Actions run and jobs from the fixed host token; no CI response is
stubbed in this command or in the product path. The verifier remains the gate
before any later owner-controlled operation, and apply remains disabled here.
The owner finalizer does not download or transfer artifacts, accept
URLs/paths from callers, execute a shell, access the host, or install a key.
The separate bundle importer below only takes bytes already placed in a fixed
local drop directory. There is still no Actions transport to that drop
directory and no transfer of the resulting strict stage to the fixed updater
host directory. Consequently this is not a complete first-run handoff or
SSH-free update path. Tests use ephemeral keys and a fixture Actions source
only to prepare a temporary verified wheel candidate; actual private CI,
owner key provisioning, and host acceptance were not exercised.

Для `tar.zst` candidate добавлен отдельный локальный этап:
`offline_bundle_import.py <SHA-40> <run-id> <attempt> <SHA-256>`. Он читает
только ожидаемое имя bundle и `candidate-evidence.json` из фиксированного
`~/.local/share/jarvis-core-owner/candidate-drop`, сравнивает файл с отдельно
полученным ожидаемым digest, проверяет CI evidence schema, repository, commit,
run/attempt, target и zstd frame magic, затем атомарно публикует
неизменённые файлы в запечатанный owner inbox. Evidence само по себе unsigned
и сообщает `conclusion=unknown`; команда не выдаёт его за CI proof и не
распаковывает tar.

Затем `offline_owner_handoff.py <candidate-id>` распознаёт bundle-stage,
требует явное подтверждение точного SHA/digest/run/attempt, подписывает
стандартный strict release stage с оригинальным `tar.zst` и добавляет attempt
в owner approval. `ReleaseVerifier` для `.tar.zst` сравнивает approval attempt
с текущим run и требует успешный `bundle-install-acceptance` job наряду с
обычными CI jobs. Для wheel path прежние требования сохранены. Приёмочные
тесты создают временный USTAR+zstd bundle с тем же layout/evidence shape и
используют только fixture key/CI client; это не проверка live CI и не запуск
bundle вне temporary fixture. Верификатор bundle-требований теперь требует
`bundle-install-acceptance` успешным в точном run/attempt; wheel-only verifier
сохраняет старый набор CI jobs.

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

## Неопределённый статус обновления

`get_core_update_status(update_id=…)` сохраняет прежние значения `status` и
дополнительно показывает `recovery.terminal_evidence`: `persisted`, если
прочитана проверенная терминальная запись, `not_observed`, если запись не
найдена, или `unavailable`, если outbox не удалось проверить. Без `update_id`
поле `outbox_read` отличает успешное чтение от недоступного outbox.

Updater удаляет запрос из очереди перед применением. Поэтому `not_found` с
`recovery.assessment=indeterminate` не подтверждает, что обновление не
запускалось или уже закончилось. Проверяйте `update.terminal` и состояние
ограждения отдельно через `get_maintenance_status`; даже `normal` не доказывает
исход обновления для конкретного ID. Не запускайте повторное применение на
основании одного `not_found`. Запрос статуса не меняет очередь, файлы и fence.
