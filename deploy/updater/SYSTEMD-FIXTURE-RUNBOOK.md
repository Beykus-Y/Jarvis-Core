# Disposable systemd fixture

The separate `Updater disposable systemd fixture` Actions workflow uses
`ubuntu-24.04`, a fresh GitHub-hosted VM, and read-only repository permissions.
It does not inherit the checkout token, use repository secrets, or contact a
private CI API. The script exits before setup unless `RUNNER_ENVIRONMENT` is
`github-hosted`, systemd's manager API responds, and the process is root inside
that VM. A manager state of `starting` is accepted only when PID 1 is verified
as systemd and `systemctl show --property=Version --value` returns a version.
The fixture then checks every generated unit's loaded/active/running/success
state, exit code, and PID at initial start, after successful switch, and after
rollback. A manager state alone is never treated as unit health.

The run creates three unique `jarvis-updater-fixture-<run>-<attempt>-<nonce>-*`
units under `/run/systemd/system`, a disposable outbox-reader group, temporary
release/staging/SQLite/key/config/outbox directories, one ephemeral Ed25519
keypair, and a loopback-only HTTP/MCP fixture with an ephemeral bearer value.
It installs synthetic wheels via `pip --no-index`, checks authenticated health,
performs one passing switch and one failing health switch with rollback, checks
the `root:<fixture-group>` `0440` outbox read for the control identity and deny
for the worker identity, then stops/removes its exact units, reloads systemd,
deletes the test group and temporary tree. No production service, path, key,
OAuth client, or database is used.

If the workflow reports that GitHub's runner is not an isolated hosted VM, lacks
a running systemd manager, or lacks permission to create/remove its synthetic
units/group, do not remove the guard or retry on a persistent host. The only
fallback is an owner-authorized disposable Ubuntu 24.04 VM with systemd as PID 1
and root access to its own fixture units/group. Run the same reviewed fixture
source there only after its runner identity check is deliberately adapted and
reviewed for that one-use VM. Keep unit prefix `jarvis-updater-fixture-`, bind
all sockets to `127.0.0.1`, and use the same synthetic test inputs; do not use
panel credentials or production paths. If those conditions cannot be
established, leave the systemd cutover unverified and apply disabled.

An earlier run at PR #15 head `61c741cf29ea55899f58830db65a37b8362c0643`,
hosted run `47417107215`, exited before fixture setup because the manager
remained `starting`; another attempt's loopback API did not become reachable.
The later #15 fixture patch at `3ac7e43cf53360e878fb20634967f5efffe4b972`
recorded manager API readiness and per-unit health and was reported successful
at run `47420777988`. The combined #17 head still needs its own exact-head
systemd workflow result; do not transfer #15's result to #17.

This harness proves the adapter's ordering against synthetic systemd services
and a fixture fence. It does not exercise the application maintenance sidecar
from PR #17. That integration still needs the exact merged runtime plus a
separate authenticated process test before any apply can be considered.
