# Recovery status integration contract

`recovery_status.py` is a read-only diagnostic. It reads the protected
apply-journal record, the maintenance sidecar in SQLite read-only/query-only
mode, and any already-published terminal record through
`DurableOutcomeOutbox.read()`. It does not acquire or create locks, rewrite the
journal, publish an event, change the fence, start/stop services, or restore a
backup. `writer_exclusivity` is always reported as `unverified`.

The journal and terminal outbox retain their root-owned trust boundary, while
the maintenance sidecar is created by the control runtime and must be checked
against that runtime's separately trusted UID. `RecoveryPaths` therefore has
distinct `journal_owner_uid`, `outbox_owner_uid`, and
`maintenance_owner_uid` fields. It never infers the maintenance UID from the
file's observed owner. The current repository contract identifies the sidecar
as `<settings.data_dir>/maintenance.sqlite3` but does not define the concrete
installed `data_dir` or a trusted control-service UID resolver. Consequently
the defaults `maintenance_db=None` and `maintenance_owner_uid=None` are
deliberately unconfigured and are not working production defaults. A future
trusted local composition must provide both the maintenance path and UID from
its installed service configuration; do not accept either from an MCP caller
or infer the UID from `stat()`.

When an update journal exists but the terminal outbox record is absent or
invalid, the diagnostic returns `manual_recovery_required`. In particular,
`resume_requested`, `rollback_resume_requested`, `resumed`, and `rolled_back`
do not by themselves become a successful or rolled-back terminal result. The
current maintenance mode and generation are observations only; they do not
prove which side of a lost resume response committed. No journal and no
terminal record is `indeterminate`, not success.

A separately verified existing terminal outcome remains visible even if the
maintenance identity is unconfigured or its sidecar is unavailable. The
diagnostic reports fence observation separately (`observed`,
`unconfigured`, or `unavailable_or_invalid`) and does not downgrade a persisted
terminal record to `manual_recovery_required` solely because fence state could
not be read. A known journal/outbox commit conflict still requires manual
recovery; both pieces of evidence remain in the returned diagnostic.

## Minimum coordinator integration

Do not let this reader synthesize events. To publish a recovery diagnosis, a
future coordinator must, under the same exclusive `apply.lock` used by
`ApplyAdapter`:

1. Confirm that no apply writer remains active, then reread the journal,
   current maintenance state, and terminal outbox record. Keep the fence and
   database unchanged during this inspection.
2. If no terminal record exists and the outcome remains ambiguous, publish only
   `manual_recovery` via `DurableOutcomeOutbox.record()`. Never infer
   `succeeded` or `rolled_back` from `resume_requested` or
   `rollback_resume_requested`.
3. Keep `update_id` unchanged so the existing stable event ID remains
   idempotent, and treat a conflicting existing terminal as a manual conflict.
4. Extend the durable journal with an immutable original `started_at` before
   constructing the existing terminal schema. The current journal stores only
   the last `updated_at`, so it cannot supply the outcome start time. Also
   extend the event schema to represent unknown health explicitly; five `false`
   health booleans are not evidence that all checks failed.

Until those coordinator, timestamp, and schema conditions are implemented,
the only supported recovery result is the read-only diagnostic. A caller must
retain manual control of any unresolved fence.
