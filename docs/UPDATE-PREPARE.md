# Подготовка обновления Jarvis Core без SSH

## Контракт manifest

`prepare_update(commit)` читает только фиксированный package resource
`jarvis_core/release_manifest.json`; вызывающий не задаёт путь, URL или источник.
Manifest не содержится в исходном DEV по умолчанию: пока release packaging не
вложил его, инструмент возвращает `manifest.state=missing`, `status=blocked`,
CI и artifact `not_performed` и остальные live facts как `unknown`.

При выпуске разработчик/доверенный release builder формирует manifest для
конкретного artifact и включает его в wheel/package. Версионированная форма:

```json
{
  "schema_version": 1,
  "repository": "Beykus-Y/Jarvis-Core",
  "candidates": [{
    "commit": "<полный lowercase SHA-40>",
    "artifact": {"id": "<bounded-id>", "sha256": "<SHA-256-64>"},
    "attestations": {
      "artifact": "declared",
      "ci": {"run_id": 123, "conclusion": "success"},
      "schema_migration": {"from": 4, "to": 5, "fixture_result": "passed"},
      "backup_rollback_plan": "documented"
    }
  }]
}
```

Builder должен получить commit из проверенного source checkout, связать artifact ID
и его SHA-256 после сборки, сохранить exact CI run identity и результат migration
fixture, а также указать, что backup/rollback план имеется в документации. Это
лишь декларация manifest: текущий код проверяет размер (не более 16 KiB), схему,
фиксированный repository, полный SHA и ограниченное число кандидатов. Он
вычисляет digest самого manifest, но **не проверяет подпись, CI в GitHub, digest
артефакта или наличие резервной копии на target**. Все значения manifest
публикуются в `declared`; независимые проверки остаются `not_independently_verified`
либо `not_observed`. Отсутствующие attestation поля явно попадают в `pending`.
Некорректный, чрезмерный или недоступный manifest блокирует план.

Manifest не должен содержать URL, пути, команды, host data, credentials или
секреты. CI и backup нельзя помечать в ответе как проверенные только на основании
JSON декларации. Добавление manifest в release package и внешняя проверка его
attestations — отдельная задача release pipeline; в этом PR они не реализованы.

## Текущий предел

Инструмент read-only: не выполняет fetch/build/install, не запускает system
commands, не читает live host/database, не вызывает deployment target и не
изменяет сервисы. Apply в этом интерфейсе остаётся `false`; план всегда
`ready_to_apply=false`, пока отдельный доверенный процесс не реализует и не
проверит операционные preconditions.

Будущий no-SSH путь должен быть отдельным доверенным apply-сервисом/оператором.
Он должен перепроверять источник и artifact digest, независимо валидировать CI
и миграционные испытания, до действия показать SHA и hash оператору и требовать
одноразовое истекающее подтверждение, связанное с обоими. До переключения должна
быть отмена и аудит подготовки/решения/результата. Клиент не задаёт команды,
пути, URL, systemd параметры или способ повышения привилегий.

## SQLite v4→v5, backup и rollback

В текущем source миграция v4→v5 транзакционно добавляет `base_ref` и `base_sha`
в `agent_tasks`. Успешная fixture миграция не доказывает совместимость живой
базы. Существующая процедура `deploy/UPGRADE-0.2.md` относится к исторической
установке rc2 (v3→v4); процедуру v4→v5 следует проводить только после
независимой проверки кандидата.

Перед отдельным подтверждённым обновлением оператор должен остановить запись в
приложение согласно утверждённой процедуре, сделать согласованную резервную копию
SQLite и сохранить вместе с ней соответствующий `secrets.key`, затем проверить
целостность копии. Секреты не выводить в журнал. Этот read-only tool не узнаёт,
создана ли копия и соответствует ли она target.

Для v4→v5 нет down-migration. Предыдущую БД и парный `secrets.key` можно
восстанавливать только при доказанном отсутствии любых post-cutover записей.
Если новые записи появились или их отсутствие неизвестно, откат старой копией
запрещён: сохранить live data и восстанавливаться вперёд либо вручную
согласовывать данные. Это ограничение нельзя снять одной CI-галочкой или
manifest декларацией.
