# Updater and maintenance integration boundary

The update runner is not integrated with the running Jarvis service yet. Its
transaction target is a disposable fixture; the process test starts the current
DEV MCP server, supervisor, and agent worker as three local child processes,
but the updater fixture uses a separate SQLite file. This proves process
startup and authenticated MCP reachability alongside the fixture transaction.
It does not prove that a live service database can safely be backed up,
migrated, restored, or reopened. The child processes are not systemd units.

## Required coordinator sequence

An operator-side coordinator may proceed only when it has a trusted local
operator capability, independently verified exact-SHA CI, an unexpired and
unused signed approval, and a matching maintenance generation. It must:

1. Verify the fixed repository, approved commit and artifact digest, exact
   commit CI run, and all required jobs. Pending, failed, skipped, unavailable,
   or mismatched CI blocks the operation.
2. Capture maintenance status, request drain through the trusted local
   operator boundary, and retain the returned generation. Never treat an MCP
   `write` scope or ordinary `jarvis.write` token as owner approval.
3. Wait for `health_only`, matching generation, known zero active work, and
   confirmed closed admission. A timeout, malformed/late status, unknown
   generation, or unavailable evidence stops the operation and requires
   manual recovery; it must not cancel active work.
4. Preserve the maintenance sidecar and initialized marker outside the
   application database backup. Stop external writers, take a verified backup
   of the application SQLite database, keys, and configuration, and record
   update progress in an independent durable outbox that is not rolled back
   with the application database.
5. Migrate and switch the staged release while the same generation remains
   fenced. Run worker, supervisor, API, database, and authenticated MCP
   read-only health checks. Health must be read-only and must not start
   delivery, reconciliation, OAuth cleanup, task recovery, or other effects.
6. If health fails and the fence is positively confirmed unchanged with no
   writes after the snapshot, restore the release and database before
   reopening. If the fence is late, unknown, changed, or any write may have
   occurred, do not restore the database automatically: retain the fence and
   require manual recovery. Before rollback and again before restoring the
   database, independently reread the sidecar and require the exact captured
   generation, `health_only`, `active_tasks_known=true`, `active=0`, and
   `accepting_work=false`. A lost response, false/unknown state, changed
   generation, `normal`/post-resume state, or nonzero/unknown active count is
   manual recovery; never restore the database in those cases.
7. Resume only with the same generation after all checks pass. Record
   `ready_to_unfence` durably before resume and `succeeded` only after a
   matching successful resume. Keep update events in the independent outbox;
   delivery through the current MCP event route is not claimed here.

## Current process harness

`test_current_dev_process_integration_uses_authenticated_mcp_and_temp_sqlite`
starts three real CLI subprocesses with a sanitized temporary environment,
registers a test-only OAuth client against loopback, proves unauthenticated
ping is rejected, then performs authenticated `tools/call ping`. It exercises
fixture candidate switching, authenticated health success, health-failure
rollback before the fixture fence is released, and unknown-fence manual
recovery. The fixture database and running service database are intentionally
different because the current DEV process stack is not in health-only mode.
Consequently the fixture rollback test is not evidence of rollback safety for
the service database.

## Durable terminal event bridge contract

`update_event_bridge.py` defines a portable testable adapter, not native
production delivery. The only accepted outcome fields are `schema_version`,
`update_id`, `commit`, `status`, `timestamps`, `health`, and `rollback`; unknown
fields and nested fields fail closed. Health is restricted to boolean values
for `database`, `api`, `mcp`, `supervisor`, and `worker`. The terminal status and
rollback result must agree. No credentials, logs, arbitrary metadata, paths, or
callback URLs can enter the event payload.

The updater writes one immutable `<update_id>.json` record to the fixed
operator-owned update outbox, outside the application SQLite rollback
snapshot. A stable event ID is derived from `update_id`. Import is repeatable:
the MCP event adapter must atomically insert-or-ignore by that ID, reject an
ID reused with different data, and queue only matching active authorized
subscriptions in the same transaction. The outcome remains in the external
outbox, so a crash after event persistence but before importer completion is
recovered by re-importing the same ID after MCP restart, including after a
release/database rollback.

The importer must hold the maintenance gate's cross-process `admission()`
transaction across event insertion and delivery-queue creation. That serializes
the write with a transition to `draining`/`health_only`; it must refuse
missing, malformed, draining, or `health_only` state. The event delivery worker
must separately acquire the maintenance gate before dispatching. This prevents
health-only checks from writing the application DB or starting outbound
effects. The fixture models this admission boundary and a SQLite-backed fake
EventService, including an injected crash after event commit and retry after
bridge recreation. The existing MCP event catalog does not yet define
`update.terminal`, and the real `EventService` is not connected to this bridge.
Therefore no native event delivery or production idempotency is claimed.

Integrating with the shared maintenance PR requires a trusted local operator
capability for update orchestration, plus the runtime owner's agreed event
admission lease and stable-ID idempotent import API. Ordinary public
`jarvis.write` authorization is not owner approval. No health-only or
production apply is exposed by this bridge.

The systemd manager is absent in the isolated CI container, so this harness
makes no systemd stop-timeout or cgroup claim. No production endpoint, process,
database, OAuth client, key, or service configuration is used. Operational
apply remains disabled until the maintenance owner capability and a shared
read-only health-only process test can be exercised against the exact merged
runtime contract.
