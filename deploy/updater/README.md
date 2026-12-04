# Локальная проверка release bundle

`update_runner.py` сейчас предоставляет только проверку и dry-run. Команда
принимает идентификатор каталога в заранее заданном локальном staging-каталоге;
она не принимает URL, путь, команду или shell-аргументы для установки:

```text
python deploy/updater/update_runner.py <stage-id>
```

Фиксированный комплект содержит `release-manifest.json`, его сырую Ed25519
подпись в `release-manifest.sig`, `approval-ticket.json`, подпись ticket и один
артефакт. Подписываются точные байты JSON. Схема manifest — v1 из задачи:
точный репозиторий, SHA-40 коммита, имя и SHA-256 артефакта, CI run с
`conclusion=success`, успешная fixture миграции и план backup/rollback. Ticket
отдельно подписан тем же закреплённым ключом и привязан к хешам manifest и
артефакта, коммиту, сроку действия и уникальному approval id. Ключ должен быть
установлен администратором заранее по фиксированному пути; этот код не создаёт
ключи и не меняет доверенный ключ.

Передача без SSH: CI публикует bundle как artifact, а владелец подписывает
точный manifest и отдельный ticket на доверенной машине. Пакет можно передать
через аутентифицированный provider console/file handoff и положить в заранее
подготовленный локальный staging inbox. На целевой машине каталог и файлы
запечатываются с ожидаемыми владельцем и правами. Не следует давать MCP/OpenCode
доступ к inbox или install executor. Входящий root HTTP endpoint и загрузчик по
произвольному URL не нужны.

## Почему apply выключен

Текущий runtime startup запускает OAuth cleanup и фоновые workers; блокировка
только `start_agent_task` не гарантирует отсутствие записей. Пока нет общей
durable maintenance fence, которая атомарно запрещает все записи и внешние
эффекты, ждёт активные задачи без их прерывания и удерживается при fenced health
проверках, operational apply отсутствует. Поэтому CLI не имеет команды apply;
установку нельзя выполнить этим модулем.

В тестах есть fake target для проверки предполагаемого порядка: fence, drain,
остановка writers, backup, migration, switch, restart/health под fence,
durable update event и только затем снятие fence. Это не производственный
адаптер. Реальный event outbox и его последующая доставка после запуска MCP не
интегрированы. При timeout drain модель оставляет активные jobs нетронутыми.
Автоматический возврат БД допустим только если fence всё ещё подтверждён; при
неизвестном или открытом write boundary результат — manual recovery.

До включения operational apply отдельно нужны интеграция fence со всеми
писателями, drain API, backup SQLite/keys/config без раскрытия, ограниченный
restart/health путь и durable update-event outbox вне восстанавливаемого
snapshot. Не применять этот пример на production host.
