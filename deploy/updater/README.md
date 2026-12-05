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

Owner config и команда есть в исходниках `deploy/updater`, но текущий offline
candidate включает приложение, venv, runtime target и wheelhouse; он не включает
отдельную updater-копию. Поэтому владелец должен отдельно установить reviewed
updater source и его pinned runtime в защищённое место до первой установки.
Этот bootstrap/путь исполнения пока не проверен на disposable systemd host;
не исполнять приведённый CLI syntax на panel как готовую процедуру.

Workflow `Updater disposable systemd fixture` пока остаётся синтетическим:
создаёт тестовые wheels, fake CI/key и запускает роли `systemd_fixture` из
checkout. Он не устанавливает текущий official candidate и не запускает три
службы из установленного release. В Cloud нет systemd manager. Workflow имеет
только `contents: read`; чтобы получить завершённый run artifact из другой
Actions workflow, runner потребовал бы отдельный Actions-read доступ. Этот draft
не добавляет такое permission. Поэтому systemd install/health/rollback именно
для official candidate остаются не доказаны.

До owner-only disposable acceptance нельзя считать bootstrap или apply
готовыми. Принимающая проверка должна подтвердить `ExecStart` источники,
trusted updater config/key, exact CI, happy path, forced health rollback на
временной SQLite, и отказ при unknown fence. Никаких production/panel команд,
systemd unit-файлов, ключей, token provisioning или применения этот PR не
выполняет.
