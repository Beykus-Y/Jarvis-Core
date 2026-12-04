# Isolated maintenance and fixture integration evidence

This candidate combines the verified source snapshots of #13, #16, and #15
for review in one integration branch. The #15 fixed-target apply adapter is
disabled by default and is not host-ready. No host service, deployment system,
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
switch or a full production transaction. The separate updater tests exercise
their SQLite fake target and use a different DB from the process stack. The
new #15 adapter and its disposable VM test harness still require independent
review; they are not evidence that systemd or a live host is safe to update.

## Native terminal update events

`update.terminal` is present in the native `events/list` catalog and uses the
normal `events/subscribe` route. Subscribing uses the existing `jarvis.write`
scope; begin/resume still require the separate explicit `jarvis.maintenance`
scope. No new token scope or default was added. The event schema permits only
the update ID, commit, terminal status, bounded UTC timestamps, five health
booleans, and rollback status. It carries no paths, logs, secrets, or arbitrary
metadata.

Runtime import reads only the fixed
`/var/lib/jarvis-core-updater/update-outbox` directory used by the #15 updater.
It does not create the directory or accept a caller-supplied path. Records are
bounded, immutable JSON files. Missing outbox means no pending events; invalid
permissions or records fail closed for updater notifications. Import runs
only after normal admission is available: at normal startup or after a
successful resume commit. It does not read the outbox or dispatch while
`draining` or `health_only`.

The fake fixture writes records as the test account into a `0700` directory,
with `0400` files. These user-owned fixtures do not test host permissions; the
test-only staging hook is limited to those temporary paths. Separate policy
tests use synthetic UID/GID and mode metadata: only a non-root reader in the
dedicated control group is accepted; a worker UID outside that group, root as
the runtime, wrong owners/groups, writable modes, other-access modes, and
hard-linked records are rejected.

The production handoff contract is strict: the fixed outbox directory must be
root-owned, owned by the dedicated `jarvis-control` reader group, and exactly
`0750`; records must be root-owned, in that same reader group, single-link
regular files, and exactly `0440`. Its parent must be root-owned and not
group/other writable; a conventional root-owned `0755` system parent is allowed
because only the outbox itself grants listing/traverse to the control group.
The `jarvis-core` process must be a non-root member of the reader group.
`jarvis-exec` must not belong to that group. ACLs must not grant access beyond
this contract. The service opens fixed paths with no-follow flags and only reads
bounded records. The #15 writer now emits `root:jarvis-control 0440` records;
the code and fixture contract match, but the hosted systemd acceptance run is
still failed and must pass on a disposable VM before any host use. No host
groups, directories, ACLs, chmod/chgrp, or permissions were changed here.
Missing or rejected metadata prevents update notifications.

Event IDs are stable hashes of the update ID. The app database uses that ID as
its event-occurrence key. A separate service-owned
`update-event-deliveries.sqlite3` journal under `data_dir` records accepted
webhook IDs outside the app database snapshot. After restoring a snapshot from
before an already accepted delivery, re-import consults that journal and
does not enqueue a second webhook. A crash after remote webhook acceptance but
before the journal commit can still cause a retry; the stable webhook ID lets
the consumer deduplicate that narrow at-least-once case. Exactly-once network
delivery is not claimed.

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
The native update event path is isolated test evidence only; real artifact
apply and host systemd integration remain blocked. Until the full acceptance
set is met there is no apply path and no deployment action.
