# Maintenance admission and health-only contract (v1)

This contract is for the separate update runner/updater. It does not perform an
update, run a command, select a URL, or change host privileges. The fixed
maintenance state lives at `<data_dir>/maintenance.sqlite3`, beside a durable
`maintenance.sqlite3.initialized` marker and outside the application SQLite
snapshot. Database rollback must preserve this fence/marker unchanged; neither
file belongs in a restorable database snapshot. Missing/corrupt state is
fail-closed.

## MCP surface

- `get_maintenance_status` (read scope): read current state without creating or
  repairing the sidecar. Missing or corrupt state is reported as `unknown`.
- `begin_maintenance(timeout_seconds=300)` (`jarvis.maintenance` scope only): close new admissions,
  allow accepted tasks and their supervisor finalizers to finish, then enter
  `health_only` only after active work reaches zero. Timeout leaves the fence in
  `draining`; it never cancels work. Call again with the same generation to
  continue draining.
- `resume_maintenance(generation)` (`jarvis.maintenance` scope only): initialize normal background
  services while still fenced, then atomically reopen admissions only if startup
  succeeds and the generation still matches. Pending simulated work is scheduled
  only after the matching generation commits. Failure/cancellation before commit
  leaves the fence closed. An error/cancellation after commit reports the actual
  gate state as `outcome=committed`, `state=degraded`, and requires manual
  recovery; it is never described as rollback-safe.

The separate `jarvis.maintenance` OAuth scope is omitted from OAuth defaults.
The normal `jarvis.read` / `jarvis.write` scopes cannot drain or resume, and the
unauthenticated local MCP mode cannot call these operator methods. Only an
explicitly authorized operator client may request the separate scope. The
independent local updater integration should use the same status / begin / resume
semantics through a trusted local adapter; it must not borrow an ordinary MCP
session. No API accepts paths, commands, URLs, service names, or secrets.

## State schema

```json
{
  "mode": "health_only",
  "generation": 17,
  "updated_at": "2026-12-04T18:00:00.000Z",
  "accepting_work": false,
  "active": 0,
  "active_tasks": 0,
  "active_effects": 0,
  "active_tasks_known": true,
  "state": "observed"
}
```

`mode` is one of `normal`, `draining`, `health_only`, `error`, or `unknown`.
`unknown` is an observation result only; it never initializes or mutates the
fence. `active_tasks` counts distinct queued/running tasks and task-finalizer leases.
`active_effects` counts transient supervisor and event-delivery leases;
`active` is their sum and is the drain/resume gate. Drain may return
`health_only` only when `active` is zero. Each lease records its owning process; only the singleton supervisor may
clear supervisor leases after owning its process lock, while other stale leases
are cleared only after their process is proven absent. `active_tasks_known=false`
means the application DB could not be read; that state cannot satisfy the
updater's drain check. Generation increases when
normal transitions to draining and again when a matching resume succeeds.
Malformed or unavailable fence state reports `error` and rejects writes.

## Ordering and effects

Task admission and queue insertion share a cross-process SQLite sidecar
transaction, so a task is either inserted before drain closes or rejected after
it. The sidecar is separate from the application DB and its snapshot. The
supervisor records an activity lease from claim through terminal event
publication and cleanup. Health-only transition checks the application task
rows and leases under the fence transaction; once idle, the control runtime and
supervisor stop their workers and close their read-write application DB
connections. The MCP runtime then reopens its connection in read-only mode. The
supervisor process lock makes stale lease cleanup safe after a confirmed
supervisor restart.

While `draining`, new simulated/agent tasks, cancellation requests, event
subscription changes, and OAuth mutation endpoints are rejected. Already
accepted simulation/agent work may complete. Event delivery stops admitting new
attempts and any in-flight attempt is tracked and must finish or cancel before
health-only can be reached. A drain timeout returns the current active count and keeps admission closed. It does not cancel or signal workers.

In `health_only`, the MCP runtime reads the application SQLite in read-only
`query_only` mode. It does not load the webhook secret key, clean OAuth rows,
recover tasks, dispatch webhook deliveries, or run the supervisor's recovery,
monitor, model-state, or claim loops. The agent supervisor waits on the fence
without opening the application database. MCP health/info and database checks
are read-only; task, OAuth, and event mutations are denied until a matching
resume completes.

Read-only inspection of absent, partial, or corrupt fence state returns unknown
and creates no files. Mutations fail closed until an explicit startup
initialization has established a valid sidecar and marker. If the application DB
or active-task evidence is unavailable, treat readiness as unknown and block
update/resume as appropriate. A restored
application DB must never reset `health_only` to `normal`; preserve the separate
sidecar and marker across backup restore. The independent updater owns CI
verification, backup, switching, post-switch health checks, durable update
outbox/events, and rollback policy.
