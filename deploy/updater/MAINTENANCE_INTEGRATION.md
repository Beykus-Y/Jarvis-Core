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
   require manual recovery.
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

The systemd manager is absent in the isolated CI container, so this harness
makes no systemd stop-timeout or cgroup claim. No production endpoint, process,
database, OAuth client, key, or service configuration is used. Operational
apply remains disabled until the maintenance owner capability and a shared
read-only health-only process test can be exercised against the exact merged
runtime contract.
