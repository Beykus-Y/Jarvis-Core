# Isolated maintenance and fixture integration evidence

This candidate combines the verified source snapshots of #13, #16, and #15
for review in one integration branch. It does not connect the updater to the
runtime and does not enable apply. The release verifier remains read-only; the
coordinator remains a fake-target model. No host service, deployment system,
production database, or credential is used.

## Reproducible process test

Run `uv run --extra dev pytest -q
tests/test_update_runner.py::test_process_maintenance_uses_one_shared_application_database`.
The test starts MCP, supervisor, and worker as three subprocesses on loopback,
authenticates test OAuth clients, and uses the application's own temporary
SQLite file for every drain, backup, fixture write, restore, and reopen check.
It verifies that a `jarvis.read` token cannot call the owner-only drain tool;
an explicitly scoped `jarvis.maintenance` test token can drain to
`health_only` with known zero active work; authenticated MCP health remains
available; a failed fixture health predicate restores the same DB snapshot
before resume; a successful fixture candidate value survives resume and DB
reopen; and a changed fence generation after a fixture commit leaves the DB
untouched for manual recovery.

The candidate value in this test is a SQLite fixture marker, not an installed
wheel or application-code switch. It therefore proves runtime fencing and
same-file backup/restore behavior, but does not prove the updater's release
switch, native update-event delivery, or a full production transaction. The
separate updater tests exercise their SQLite fake target and currently use a
different DB from the process stack.

## Review boundary and remaining acceptance

No systemd manager is available in this isolated environment. The test does
not establish unit stop/start ordering, host cgroup behavior, service restart
timeouts, or external writer shutdown. Do not treat the combined candidate as
production-ready. Before any owner-run update, all nine release acceptance
requirements in the operator plan must be independently reviewed and proven
on the intended host, including the trusted owner boundary, fresh exact-SHA CI,
durable drain with `active=0`, coherent DB/key/config backup, atomic artifact
switch, read-only health across worker/supervisor/API/DB/MCP, fail-closed
rollback rules, independent durable update events, and recovery evidence.
Until then there is no apply path and no deployment action.
