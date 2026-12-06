# Owner-approved worker slot changes

The existing `request_core_update` tool may attach `worker_slots` (an exact JSON
integer from 1 through 3) to a release request. Omission preserves legacy
behavior and leaves both installed EnvironmentFiles untouched. `true`, floats,
strings, values outside the range, and caller-supplied paths or commands are
rejected. Requests with a slot selection use request schema 2 so an older
independent updater rejects them instead of silently dropping the selection.
Use an ordinary core update first to install the updated independent updater;
only a later owner-approved request can use schema 2. A worker-slot request
must target a commit distinct from the installed release: reapplying the exact
same release for a config-only change is unsupported. From a standard one-slot
0.2.6 installation, first install a newer release carrying the schema-2
updater, then use a separate owner-approved request for a still newer distinct
release when changing slots. The same 0.2.6 release cannot serve that second
request.

The confirmation page displays the requested count alongside the immutable
release tag, commit, asset name, and digest. Owner password confirmation copies
the count into the approved request; the updater still verifies the release
manifest and asset digest as usual. While services are drained and stopped, it
backs up both the control and worker EnvironmentFiles, changes only
`JARVIS_AGENT_MAX_CONCURRENCY`, and restarts the services. It then requires
`get_agent_limits` to report both the requested control limit and an explicit
`worker_runtime` object with `status: "ready"` and the same
`max_concurrency`. The maintenance token is provisioned with both
`jarvis.read` and `jarvis.maintenance`; `get_agent_limits` requires only
`jarvis.read`, so this local read is authorized without expanding token scope.
Any missing or mismatched evidence triggers the existing
rollback, including restoration of both EnvironmentFiles before restart and
maintenance resume. CPU and memory budgets are not modified.

**Runtime integration prerequisite (#42):** the current DEV `get_agent_limits`
does not report the worker process's live configured concurrency. Therefore a
slot-change request against that runtime intentionally fails closed and rolls
back; a configured EnvironmentFile value or `systemd is-active` is not proof of
the running worker's limit. #42 must add a truthful worker runtime report with
the exact shape above, sourced from the running isolated worker (unknown or
stale status must not count as ready), and extend its disposable systemd
acceptance to change and verify both EnvironmentFiles across restart and
rollback. Before applying a requested change, the updater also requires both
existing files to agree (an omitted key means the code default of 1) and saves
both private backups plus the previous-release marker durably before replacing
either file. The shared cgroup remains unchanged; start at 1 and only choose 2 or
3 after a separate measured capacity decision. This PR does not enable or
apply a change automatically and does not claim a production or panel test.
