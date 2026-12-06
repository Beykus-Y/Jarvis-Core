# Worker concurrency enablement

The concurrency controls are opt-in. Both control and worker settings default
to one task, so existing installations retain serial execution.

The current worker and supervisor each read the same concurrency setting
from their own process environment:

| Process | Environment variable | Default |
| --- | --- | --- |
| MCP/control and supervisor | `JARVIS_AGENT_MAX_CONCURRENCY` | `1` |
| isolated worker | `JARVIS_AGENT_MAX_CONCURRENCY` | `1` |

The worker accepts values from one through three. Keep the value at one unless
the exact source SHA has passed the systemd acceptance and the control process
and worker service both receive the same value. The production read-only
observation provided for this acceptance confirmed the worker in
`/jarvisworkers.slice`, with `cpu.max=200000 100000`,
`memory.max=2147483648`, `Delegate=no`, `ProtectControlGroups=yes`, and
`NoNewPrivileges=yes`. The slice is one total budget for all worker processes,
not a per-task limit. Do not increase its CPU or memory limits to enable
concurrency.

## Owner-operated rollout

1. Keep both variables at `1` until the exact candidate has passed its unit
   tests and `Worker concurrency systemd acceptance` on the same source SHA.
2. Confirm the system manager uses cgroup v2, `Slice=jarvisworkers.slice`, and
   the worker PID plus all task children remain below `/jarvisworkers.slice`.
   Do not substitute a user-manager slice with the same name. Keep the existing
   aggregate CPU and memory ceilings unchanged. The acceptance separately
   rejects sibling paths and cgroups above either ceiling.
3. For the first increase, set both values in the owner-managed control
   and worker environment files to `2`. Keep all existing resource caps,
   service isolation, and paths unchanged.
4. Restart the control/supervisor and worker using the already-approved
   maintenance procedure. Check status/readiness and verify tasks run in
   separate worktrees and the fourth task waits until a worker lane is free.
   Measure and record aggregate memory use under two representative concurrent
   tasks from the shared system cgroup. `memory.max` is only the ceiling and
   does not prove available RAM. If the measured workload does not leave
   owner-approved headroom within the existing 2 GiB budget, return to `1`.
5. Treat the increase from `2` to `3` as a separate owner decision. Only after
   reviewing the measured aggregate cgroup use at concurrency `2`, set both
   values to `3` and repeat the same observation. Keep the slice limits
   unchanged.

## Return to serial execution

Set both variables back to `1`, then restart the same control/supervisor and
worker through the approved maintenance procedure. Do not edit the slice or
terminate tasks to force the change; normal shutdown/drain behavior must finish
first. This document is guidance only; no service or host configuration was
changed by adding it.

The systemd acceptance workflow runs only on a disposable GitHub-hosted Ubuntu
22.04 runner with a local fake OpenCode executable. It validates that three
actual fake OpenCode processes and their child processes belong to the same
`/jarvisworkers.slice`, a fourth spec remains unclaimed until a lane frees,
cancellation leaves neighboring process trees alive, and terminal statuses
arrive. It separately checks rejection of the wrong sibling path, CPU above
budget, and memory above budget. The observed `memory.max` is a configured
ceiling; the fake fixture does not prove free RAM or real-world RAM headroom.
The jobs use real temporary Git worktrees. It does not exercise a live
provider, production host, or the full MCP request path.
