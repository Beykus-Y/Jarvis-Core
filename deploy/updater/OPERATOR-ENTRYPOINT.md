# Локальная точка оператора (dry-run)

На этой ветке доступна только проверка уже staged release:

```text
python -m deploy.updater.operator_entrypoint STAGE_ID
```

Команда принимает один `stage_id`, использует фиксированные локальные пути из
`update_runner._cli_paths()` и существующий `ReleaseVerifier`: проверяет
подпись владельца, digest артефакта, срок/повтор approval и точный CI run с
обязательными jobs. Успех означает только `verified_dry_run`.

Apply явно остановлен: репозиторий пока определяет только протокол
`MaintenanceTokenSource`, но не устанавливает доверенный локальный provider
capability `jarvis.maintenance`. Поэтому entrypoint не создаёт apply target,
не читает токены и не вызывает `ApplyAdapter`. Обычный `jarvis.write` не является
операторским разрешением. Дополнительные аргументы, включая token и флаги
применения, не принимаются.

В одноразовой fixture тесты отдельно подтверждают отказ maintenance boundary
для write-only token и отказ fixed target при отсутствующем disposable marker.
Они не доказывают установку/владение настоящей systemd VM или возможность
применения release.

Владельцу остаются ручными: установка доверенного локального источника
capability по согласованному контракту, создание disposable marker только на
отдельной disposable VM, выдача/подписание approval и передача staged bundle.
После появления trusted provider потребуется отдельный review и интеграционный
тест на disposable systemd target; этот entrypoint сам никогда не применяет
обновления.
