# Fixed-target apply adapter contract

`deploy/updater/update_runner.py` is the independent local CLI. Normal use only
verifies a staged release; `--apply <stage-id>` requires root and a strict
owner-managed config at `/etc/jarvis-core-updater/operator.json`. The config
pins one SHA and artifact digest and must match compiled verification paths,
target paths, and three service unit names. It is root-owned, regular, single
link, mode `0400`, and is never written by MCP or the updater. A separate
root-owned `0400` maintenance token file supplies only the pre-provisioned
`jarvis.read` and `jarvis.maintenance` scopes. No token provisioning or OAuth
change is performed by this code.

The public MCP surface has read-only `get_maintenance_status` and the explicit
operator scope for begin/resume; it has no apply, download, shell, unit, or
arbitrary path tool. The local apply CLI accepts only a stage ID. It does not
accept a URL, command, service name, target path, or GitHub run ID from caller.

## Required transaction order

1. Load and revalidate the same owner config. Require root and the fixed system
   target. Verify the owner-pinned commit and tar digest, owner signature,
   non-expired one-time ticket, and live successful exact CI run/jobs through
   `ReleaseVerifier`; consume the approval ID in the external replay ledger.
2. Read a known normal maintenance generation, request bounded drain, and
   require `health_only`, same observed generation, known `active=0`, and
   `accepting_work=false`. Unknown evidence, timeout, or nonzero activity means
   do not stop any service.
3. Stop only the three fixed services in order and wait for each `inactive`
   with PID zero. Back up SQLite via SQLite's backup API plus the key and
   service config, validate snapshots and metadata, install the offline
   `release/` tar.zst while rechecking its digest, then atomically switch the
   fixed symlink.
4. Restart only the fixed services. Require DB integrity, systemd/unit health,
   authenticated loopback MCP ping/server info, and the same held fence.
   Resume requires a newer normal generation; terminal outcome is written to
   the fixed durable outbox and imported by runtime after it is live.
5. On known health failure, confirm the same fence again before switching to
   the previous release and immediately before restoring SQLite/key/config.
   Any unknown/lost/changed fence or degraded state produces
   `manual_recovery`; do not restore the database automatically.

`FixedSystemdControl` accepts only compiled service names and verifies the
reviewed `ExecStart`, `WorkingDirectory`, user, and `EnvironmentFile` against
the installed `/opt/jarvis-core-current` release. It rejects systemd drop-ins
and `Exec*` command hooks. The expected command lines match the examples in
`deploy/systemd/*.service.example`; those files are examples, not auto-installed
units.

## What is implemented and what remains unverified

The runtime maintenance fence, explicit `jarvis.maintenance` scope,
health-only transition, out-of-database generation state, native
`update.terminal` import, and fixed updater apply state machine are present in
this stack. The CI package job now creates a second updater-runtime tar.zst from
the exact pinned wheelhouse and a fixed source inventory. Its embedded inventory
records the updater source digests and target catalog; hosted acceptance installs
it under `/opt/jarvis-core-updater/releases/{commit}` with a separate venv. The
artifact is not owner-signed, so this does not provision the owner key or
authorize a live update.

The older GitHub-hosted `Updater disposable systemd fixture` remains synthetic:
it launches fixture roles from checkout. A new `installed-runtime-systemd-
acceptance` CI job downloads the official app bundle and independent updater
artifact from the same workflow run using existing `actions/download-artifact`
access. It installs the app at the fixed test release path, runs the three fixed
`ExecStart`s and checks process cwd, OAuth metadata, authenticated MCP ping,
then exercises a deliberately broken local copy and SQLite-backup restore. The
test-only Actions evidence/owner signature are unsigned fixtures, and this job
does not invoke `ReleaseVerifier` or `ApplyAdapter` end-to-end against systemd.
Its exact-head hosted result is still pending; Cloud itself has no systemd
manager. No permissions are expanded.

Before calling bootstrap/apply ready, an owner-authorized disposable Ubuntu
24.04 x86_64 / CPython 3.12 runner must run the owner-installed updater against
one official completed CI artifact, confirm the actual unit source paths,
exercise successful health/resume and forced health rollback against a
temporary SQLite/key/config set, and prove unknown fence fails closed. No
production or panel host changes are part of this draft.
