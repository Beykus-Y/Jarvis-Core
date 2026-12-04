# Fixed-target apply adapter contract

`apply_adapter.py` is an integrable operator component. It is not imported by
the MCP server or worker, has no CLI, and is disabled unless both the adapter
feature gate and a root-owned disposable-target marker pass. Its system target
uses only the paths and three system units compiled into the module. It accepts
only a locally staged ID; it has no caller-supplied command, URL, target path,
service name, or shell string. The public verification path remains dry-run.

## Required order

1. Acquire the persistent updater apply lock. Verify the owner-signed,
   non-expired one-time ticket, exact release SHA and digest, and the exact
   successful CI run/jobs through `ReleaseVerifier`; consume the ticket in the
   external replay ledger.
2. Read a known normal maintenance generation. Request the server-side drain
   with a bounded timeout. Require a newer generation with `health_only`,
   `active_tasks_known=true`, `active=0`, and `accepting_work=false`. A timeout
   or unknown response does not signal or stop active tasks.
3. Stop the fixed worker, supervisor, and MCP service units. Back up SQLite
   through SQLite's backup API plus the encryption key and service config;
   verify snapshot integrity, preserve owner/mode, hash every file, and write
   metadata outside the database. Install only an offline signed `.tar.zst`
   `release/` tree, rechecking the artifact digest at install time. Files and
   directories become read-only before the atomic release symlink switch.
4. Start the fixed units and check SQLite integrity, system manager state,
   service activity, and authenticated loopback MCP `ping`/server-info while
   the same fence generation remains closed. Commit is recorded only after a
   confirmed fence resume with a newer normal generation.
5. On a known, non-degraded health failure, re-read the exact closed fence
   before switching back and again immediately before restoring the database.
   Any unknown/lost/changed fence, any attempted resume, or degraded state
   becomes `manual_recovery`; it never triggers automatic database restore.
   Terminal outcome and progress are written outside the rollback database.

The terminal outbox is provisioned as `root:jarvis-control` mode `0750`; each
immutable result is atomically published as `root:jarvis-control` mode `0440`.
The writer resolves that group from the local system group database, rejects a
missing group or any overlap with the isolated `jarvis-exec` account, and
checks the outbox directory before draining. It never accepts a GID from MCP,
the signed release, or a command-line caller. If the group or directory
ownership/mode is unavailable, preflight fails closed. `jarvis-control` must
contain only the approved local reader, never the worker UID.

The terminal outcome can be imported by the separate idempotent Event bridge
after MCP is back. This module does not perform that import or dispatch events.

## Integration blockers

The current checkout does not contain the shared maintenance fence contract
from the separate maintenance PR. Do not enable the adapter until it is
integrated and reviewed with its separate `jarvis.maintenance` owner scope,
health-only SQLite mode, generation sidecar, active-task count, and writer
shutdown guarantees. The three fixed unit names, paths, installed bundle
layout, key/config ownership, local token source, MCP protocol headers, and
health checks also need confirmation against a disposable host.

The adapter does not run a separate migration executable. `Database` currently
migrates when the application opens the database, so the future fence
integration must prove that startup migrations are allowed and safely isolated
under `health_only`, and that health checks cannot reopen writers. Until that
is tested on the disposable target, a restart that encounters a schema change
is an integration blocker; the adapter must not be enabled.

This Cloud environment has no running system manager (`/run/systemd/system`
is absent and `systemctl is-system-running` reports `offline`), and the process
is not root. Therefore no actual service stop/start, privileged target
preflight, trusted token use, or systemd-backed apply was run. Tests cover the
transaction model and filesystem operations on temporary files only. Before
any apply-capable integration can be considered, test on a disposable
root-owned VM with actual systemd and exactly these three units; use temporary
SQLite/key/config files, a loopback MCP server with a trusted ephemeral
maintenance capability, and an explicit root-owned disposable marker. Prove
drain timeout preserves running tasks, happy health/resume, known-health
rollback, and lost-fence manual recovery. This is a test prerequisite, not a
recommendation to run on the panel host.

The `package-candidate` job now builds an unsigned `.tar.zst` application tree
for its documented Ubuntu 24.04 x86_64 / CPython 3.12 fixture target and tests
offline dependency installation from a hashed wheelhouse. The target has not
been confirmed against the panel host; its runtime wrappers require CPython
3.12 available as `python3.12` in `PATH`. This candidate bundle is not a signed
release, and its `conclusion=unknown` evidence is not sufficient for
`ReleaseVerifier`. Operational apply remains unexposed and disabled until an
owner-signed final manifest/ticket and the actual host compatibility and
systemd integration checks are complete.

The independent workflow `Updater disposable systemd fixture` is a synthetic
hosted-runner integration test. It creates uniquely named units in `/run`, a
temporary local group, test-only Ed25519 approvals, offline wheels, and a
loopback-only authenticated MCP fixture. It runs the existing `ApplyAdapter`
state machine against those synthetic services; its fence is a temporary
fixture sidecar, not the application maintenance service. It never addresses
the three fixed production unit names or production paths. Passing this test
does not verify the application runtime's fence or enable apply.
