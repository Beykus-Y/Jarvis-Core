# Disposable systemd fixture

The separate `Updater disposable systemd fixture` Actions workflow uses
`ubuntu-24.04`, a fresh GitHub-hosted VM, and read-only repository permissions.
It does not inherit the checkout token, use repository secrets, or contact a
private CI API. The script exits before setup unless `RUNNER_ENVIRONMENT` is
`github-hosted`, PID 1 is systemd, the manager API answers, and the process is
root inside that VM.

The run verifies `/proc/1/comm` and `/proc/1/exe` are systemd and confirms the
manager API answers, separately from checking system state (`running`,
`degraded`, or `starting`). A `starting` state is accepted only if the explicit
manager API version probe succeeds; it does not imply any service is healthy.
The run only issues unit operations for the exact three
unique `jarvis-updater-fixture-<run>-<attempt>-<nonce>-*` names it generated;
it refuses a pre-existing unit file or manager entry. Manager-wide operations
are limited to read-only readiness probes and `daemon-reload`. It then waits at
most 30 seconds for those own units to become active and 20 seconds for the
authenticated loopback MCP check. On timeout it records only state and bounded
recent journal output for those fixture units, with the synthetic token and
temporary root redacted. Unmanaged unit names are never passed to start, stop,
kill, or reset-failed.

After readiness, the run creates a disposable outbox-reader group, temporary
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

The PR #15 run `47420777988` on `312d0eb7df90ce03d3a958400b6c0d44a32e935a`
demonstrated manager `starting` plus successful unit health and both switch
assertions; it was blocked only at the final required `package-candidate` gate.
In contrast, PR #17 runs `47419635942` (`cd97abd`) and `47421784553`
(`2be417c`) stopped after waiting 30 seconds for global manager state to change
from `starting`; they never probed the manager API version or started fixture
units. The bounded retry adds explicit per-unit `LoadState`, `ActiveState`,
`SubState`, `Result`, `ExecMainStatus`, and `MainPID` evidence at initial,
successful switch, and rollback checkpoints. It still requires every unit to be
loaded, active/running, successful, and have a live PID. Do not claim acceptance
unless the exact run also has the mandatory package job.

This harness proves the adapter's ordering against synthetic systemd services
and a fixture fence. It does not exercise the application maintenance sidecar
from PR #17. That integration still needs the exact merged runtime plus a
separate authenticated process test before any apply can be considered.
