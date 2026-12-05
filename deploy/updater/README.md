# Ручной операторский updater

`python -m deploy.updater.update_runner <stage-id>` оставляет read-only проверку
и dry-run. Новый `python -m deploy.updater.update_runner --apply <stage-id>` —
отдельный локальный root-only entrypoint;
MCP и worker его не вызывают. Он не принимает URL, shell-команду, имя службы,
путь target, GitHub run или candidate pin от caller.

Для apply владелец вручную устанавливает фиксированный root-owned config
`/etc/jarvis-core-updater/operator.json` с режимом `0400`. Схема строго
проверяет точные SHA-40 и SHA-256, репозиторий, закреплённый public-key path,
staging/replay/outbox/token paths, три зафиксированных unit names и все target
paths. Путь, unit, неизвестное поле, выключенный config или изменившийся config
означает отказ. Файл не создаётся и не меняется CLI.

Перед apply `ReleaseVerifier` перепроверяет Ed25519 manifest и одноразовый
approval ticket, точные candidate pins и завершённые успешные GitHub Actions
run/jobs через фиксированный API host. Required jobs включают обе Python версии,
`package-candidate` и `bundle-install-acceptance`. Pending, missing, failed,
skipped либо другой SHA блокируют запуск. GitHub read token и локальный
`jarvis.maintenance` token должны быть заранее provisioned владельцем в
отдельных root-owned файлах `0400`; CLI не выпускает и не показывает токены.

Затем используется существующий `ApplyAdapter`: проверенный drain с известной
generation и нулевой активностью, остановка и подтверждённое завершение трёх
фиксированных служб, SQLite backup API плюс key/config backup, immutable install
и atomic switch, authenticated health под тем же fence. Неизвестный fence всегда
закрывает apply/rollback. Health failure допускает возврат только пока fence
подтверждён закрытым; иначе результат `manual_recovery`. Разовый approval ID
расходуется в replay ledger до мутаций.

`FixedSystemdControl` принимает только три именованных unit-файла по
фиксированным путям. Он сверяет `ExecStart`, `WorkingDirectory`, `User` и
`EnvironmentFile` с установленным `/opt/jarvis-core-current` layout, запрещает
systemd drop-ins и command hooks. Примеры expected commands находятся в
`deploy/systemd/*.service.example`; это не bootstrap-инструкция.

## Bootstrap и ограничения

Offline app bundle остаётся отдельным приложением. `package-candidate`
дополнительно собирает updater-runtime tar.zst из того же pinned wheelhouse и
зафиксированного списка product-модулей. Встроенный `updater-runtime.json`
перечисляет SHA-256 исходников и закреплённый каталог
`/opt/jarvis-core-updater/releases/{commit}`. Тест устанавливает его в отдельный
immutable каталог/venv, затем проверяет, что updater и его `jarvis_core`
dependency загружаются из этого venv, а не из checkout или active app release.
Внешний evidence и содержимое остаются unsigned: это не owner approval или
подтверждение live Actions API.

Отдельный job `installed-runtime-systemd-acceptance` скачивает app bundle и
updater runtime из того же CI run, проверяет их unsigned evidence/digests,
устанавливает их в отдельные fixed release catalogs, запускает все три systemd
службы с `ExecStart` через `/opt/jarvis-core-current/.venv/bin/jarvis-core`,
проверяет resolved working directory и выполняет OAuth metadata плюс
authenticated MCP ping. Он затем ломает только disposable copy release,
останавливает тестовые units и проверяет восстановление прежнего symlink и
SQLite snapshot; это rollback fixture, не вызов ApplyAdapter/ReleaseVerifier.
Здесь используется артефакт этого же workflow run через
`actions/download-artifact`; workflow permissions остаются `contents: read`.

Отдельный test_actual_candidate_apply_acceptance.py проверяет ReleaseVerifier
через внутренний CIClient с внешним run/jobs снимком от read-only GitHub
connector. Зафиксированный снимок — run 47509636544, attempt 2, SHA
ce9cefecf939591aaf266d094293219a12b2bd94. Подписи manifest и одноразового
approval создаются временным ключом только в тесте. На настоящих байтах
официального bundle (sha256:5a0442ca5e71351dfc1ff5a3c476fe36167ebcb9100a3ce1402522ad539cda85)
fixture проверяет success и forced rollback через ApplyAdapter, loopback MCP
maintenance control и подписку на update.terminal, импорт terminal outcome
штатным runtime и loopback webhook callback. Тест не обращается к GitHub API:
CIClient принимает только этот фиксированный снимок, точный run id, attempt,
SHA и полный набор успешных jobs.

Это подтверждает адаптерный process fixture, но не прямой вызов
jarvis-core-update --apply: production CLI создаёт live GitHubActionsClient
самостоятельно. Тестовые signing key/approval не являются owner approval.
Для outbox интеграция проверяет режимы 0750/0440 и allow/deny
root:reader-group против worker через synthetic UID/GID; реальное kernel
root:group ownership на отдельном UID этим unprivileged тестом не проверяется.
Тест не управляет systemd и не меняет host groups. Существующие тесты отдельно
проверяют метаданные reader-group и native update.terminal delivery.

Будущий direct-apply acceptance должен состоять из двух запусков на одном exact
SHA: producer завершается со всеми нужными CI jobs и публикует artifact;
отдельный disposable consumer получает exact artifact ID/run producer,
проверяет digest, подписывает одноразовое approval и вызывает установленный
CLI. Consumer проверяет завершённый producer, а не собственный выполняющийся
run. Граница пока открыта: hosted workflow имеет только contents: read, а
GitHubActionsClient нужен Actions API read-доступ к завершённому run/jobs.
Права workflow, production CLI и provisioning токенов этой работой не менялись.

В Cloud нет systemd manager, поэтому native unit lifecycle доказывает только
GitHub-hosted Ubuntu fixture после запуска соответствующего job. GitHub run
на момент сборки ещё `in_progress`, а CI evidence и OAuth owner key здесь не
подписаны владельцем. Это не подтверждает live Actions verification или
production readiness.

До owner-only disposable acceptance нельзя считать bootstrap или apply
готовыми. Принимающая проверка должна подтвердить `ExecStart` источники,
trusted updater config/key, exact CI, happy path, forced health rollback на
временной SQLite, и отказ при unknown fence. Никаких production/panel команд,
systemd unit-файлов, ключей, token provisioning или применения этот PR не
выполняет.
