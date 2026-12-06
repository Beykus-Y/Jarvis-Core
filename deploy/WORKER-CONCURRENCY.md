# Worker concurrency enablement

The concurrency controls are opt-in. Both control and worker settings default
to one task, so existing installations retain serial execution.

The accepted environment names are implemented in the current concurrency
branch:

| Process | Environment variable | Default |
| --- | --- | --- |
| MCP/control and supervisor | `JARVIS_AGENT_MAX_CONCURRENCY` | `1` |
| isolated worker | `JARVIS_WORKER_MAX_CONCURRENCY` | `4` maximum; effective default remains `1` via the control lease |

The supervisor grants a time-bounded capacity lease; the worker clamps that
lease to its own configured maximum. A value above one is effective only when
the worker proves that its cgroup-v2 process path is inside the **system**
`system-jarvisworkers.slice` (the cgroup path is
`/system.slice/jarvisworkers.slice`) and that the slice enforces the shared aggregate
`CPUQuota=200%` and `MemoryMax=2G`. These are one total budget for all workers,
not per-task limits. Do not increase either limit to enable concurrency.

## Owner-operated rollout

1. Keep both variables at `1` until the exact candidate has passed its unit
   tests and `Worker concurrency systemd acceptance` on the same source SHA.
2. Confirm the system manager uses cgroup v2 and the existing system
   slice has no more than the documented aggregate limits. Do not substitute
   a user-manager slice with the same name. The current worker unit example
   names `Slice=jarvisworkers.slice`, which systemd maps to `/jarvisworkers.slice`;
   that does not satisfy the implementation's `/system.slice/jarvisworkers.slice`
   check. Keep concurrency at one until the unit example and release are
   reconciled to the expected nested system slice.
3. In the owner-managed control and worker environment files, set both values
   to the same integer from `2` through `4`. Keep all existing resource caps,
   service isolation, and paths unchanged.
4. Restart the control/supervisor and worker using the already-approved
   maintenance procedure. Check status/readiness and observe that the worker
   publishes the leased capacity. If the system-slice proof is absent, the
   worker deliberately falls back to one active task.

## Return to serial execution

Set both variables back to `1`, then restart the same control/supervisor and
worker through the approved maintenance procedure. Do not edit the slice or
terminate tasks to force the change; normal shutdown/drain behavior must finish
first. This document is guidance only; no service or host configuration was
changed by adding it.

The systemd acceptance workflow runs only on a disposable GitHub-hosted Ubuntu
22.04 runner with a local fake OpenCode executable. It validates overlap,
queueing, cancellation isolation, and the shared cgroup budget. It does not
exercise a live provider, the production host, or the full MCP request path.
