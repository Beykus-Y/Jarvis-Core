# Локальная проверка release bundle

`update_runner.py` предоставляет только проверку и dry-run. Проверка читает
пакет из заранее заданного локального staging-каталога и делает read-only
запрос к фиксированному GitHub API endpoint. Она не принимает URL, путь,
команду или shell-аргументы для установки:

```text
python deploy/updater/update_runner.py <stage-id>
```

Фиксированный комплект содержит `release-manifest.json`, его сырую Ed25519
подпись в `release-manifest.sig`, `approval-ticket.json`, подпись ticket и один
артефакт. Подписываются точные байты JSON. Схема manifest — v1 из задачи:
точный репозиторий, SHA-40 коммита, имя и SHA-256 артефакта, CI run с
`conclusion=success`, успешная fixture миграции и план backup/rollback. Ticket
отдельно подписан тем же закреплённым ключом и привязан к хешам manifest и
артефакта, коммиту, сроку действия и уникальному approval id. Для закрытого
репозитория CI run проверяется независимо от заявления в manifest: run должен
быть из `Beykus-Y/Jarvis-Core`, workflow `CI`, иметь точный SHA релиза и оба
успешных job: `test (3.10)`, `test (3.12)` и `package-candidate`. Последняя
собирает wheel и выполняет package smoke. Текущая базовая ветка DEV пока не
содержит `package-candidate` в workflow `CI`, поэтому verifier закрывает проверку
старых run до интеграции этого job. Pending, failed, skipped,
отсутствующий job или несовпадающий SHA закрывают проверку. URL и репозиторий
не принимаются от caller; HTTP redirect не следует. Ключ должен быть установлен
администратором заранее по фиксированному пути. API read token с минимальным
доступом Actions read хранится отдельно в root-owned файле
`/etc/jarvis-core-updater/github-actions-read-token` с режимом `0400`. Внешний
секрет не возвращается в вывод.

Передача без SSH: после подготовки артефакта внешним release process владелец
подписывает точный manifest и отдельный ticket на доверенной машине. Нынешний CI
запускает lint, format и tests; он не собирает и не публикует release bundle.
Подписанный пакет можно передать через аутентифицированный provider console/file
handoff и положить в заранее подготовленный локальный staging inbox. На целевой
машине каталог и файлы запечатываются с ожидаемыми владельцем и правами. Не
следует давать MCP/OpenCode доступ к inbox или install executor. Входящий root
HTTP endpoint и загрузчик по произвольному URL не нужны.

## Fence и durable status: ожидаемый контракт

Будущий coordinator должен использовать shared maintenance fence из основного
приложения, а не реализовывать второй fence в updater. Ожидаемый порядок:
durable drain event и атомарный запрет новых write effects; подтверждённое
`active=0` без отмены задач; остановка всех writers; согласованный backup SQLite,
keys и config; миграция и атомарный switch; restart и health под fence; внешний
durable update status/outbox с точным commit и этапами request, drain, backup,
switch, health и outcome; снятие fence только после всех PASS. Перед снятием
fence записывается `ready_to_unfence`; `succeeded` фиксируется только после
подтверждённого снятия. Outbox и
текущий итог должны жить вне SQLite snapshot, который может быть восстановлен.
Доставка event выполняется после возврата MCP. Нынешний webhook route такого
контракта не подтверждает.

## Почему apply выключен

В `apply_adapter.py` добавлен независимый фиксированный компонент для будущей
интеграции с доверенной operator boundary. Он не имеет CLI, не вызывается MCP
или worker и по умолчанию закрыт. Для его включения требуется точное
owner-approved подтверждение, успешная проверка exact CI и явный root-owned
маркер disposable target. Протокол, порядок и текущие ограничения описаны в
[`APPLY-ADAPTER-CONTRACT.md`](APPLY-ADAPTER-CONTRACT.md). В Cloud нет
работающего systemd и привилегированного disposable host, поэтому компонент
прошёл только локальные fixture и временные файловые проверки; фактические
службы не запускались. Отдельный GitHub-hosted workflow
`updater-systemd-fixture.yml` подтверждает PID 1/systemd и доступность manager
API раздельно от здоровья nonce-named fixture units. Он управляет только этими
временными units, ждёт их активность и authenticated loopback MCP с bounded
таймаутом и печатает отфильтрованные диагностики этих же units. Ранее manager
оставался `starting`; retry разрешён только если manager API отвечает. PASS
также требует реальный `package-candidate` job в CI workflow. Условие запуска и
runbook:
[`SYSTEMD-FIXTURE-RUNBOOK.md`](SYSTEMD-FIXTURE-RUNBOOK.md).

Текущий runtime startup запускает OAuth cleanup и фоновые workers; блокировка
только `start_agent_task` не гарантирует отсутствие записей. Пока нет общей
durable maintenance fence, которая атомарно запрещает все записи и внешние
эффекты, ждёт активные задачи без их прерывания и удерживается при fenced health
проверках, operational apply отсутствует. Поэтому CLI не имеет команды apply;
установку нельзя выполнить этим модулем.

В тестах есть fake target для проверки предполагаемого порядка: fence, drain,
остановка writers, backup, migration, switch, restart/health под fence,
durable update event и только затем снятие fence. Это не производственный
адаптер. Локальные SQLite fixture-тесты проверяют файловый backup, migration и
rollback на отдельной копии SQLite и fixture-копиях ключа и конфигурации;
update status записывается во внешний outbox-каталог. CI gate покрыт injected
API fixture, включая неправильный SHA, pending, failed и skipped job; API client
проверяется на фиксированные host,
repo и run endpoints. Это не означает, что в этой среде были запущены отдельные
test services или применена реальная systemd fence. Fixture проверяет формат и
границу outbox. Новый `update_event_bridge.py` задаёт тестовый протокол импорта
терминального результата: строгий allowlist, стабильный event ID по `update_id`,
idempotent retry после crash/restart и admission lease вне `health_only`. Его
SQLite EventService — fixture; каталог и production `EventService` не подключены,
поэтому нативная доставка MCP Events не заявляется. При timeout drain модель
оставляет активные jobs нетронутыми.
Автоматический возврат БД допустим только если fence всё ещё подтверждён; при
неизвестном или открытом write boundary результат — manual recovery.
Тестовая модель coordinator и будущая operator интеграция требуют перед
rollback и отдельно перед восстановлением БД повторно читать sidecar:
generation должна совпадать с удерживаемой,
`mode=health_only`, `active_tasks_known=true`, `active=0`,
`accepting_work=false`. Потерянный ответ, `normal`/post-resume, другая generation
или неизвестная/ненулевая активность означают manual recovery без возврата БД.

До включения operational apply отдельно нужны интеграция fence со всеми
писателями, drain API, backup SQLite/keys/config без раскрытия, ограниченный
restart/health путь, trusted local operator capability и подключение
idempotent update-event import к runtime. Не применять этот пример на
production host.
