# Real agent execution (0.2)

Jarvis Core is an **execution layer**, not the orchestrator. The external Jarvis
orchestrator (ChatGPT Dots) decides which model to use, how to split work, when to
retry, how to judge quality, and how to record the global journal. Jarvis Core
only launches allowed local processes, isolates them, measures them, stores local
results, and emits MCP Events.

Google Sheets and Google APIs are deliberately not part of Jarvis Core. The
orchestrator owns the global journal and analytics.

## 1. Supported executor

The first production adapter is OpenCode CLI. Verified locally against
`opencode v2.4.4`:

```text
opencode run --standalone --auto --archived --format json \
  --model provider/model[#variant] --title <title> <prompt>
opencode --version
opencode session export <session> --sanitize
opencode models
```

Facts confirmed from the installed CLI:

- `run` supports `--standalone`, `--auto`, `--archived`, `--format json`,
  `--model provider/model#variant`, `--title`, and a message argument.
- `--format json` emits JSONL events with `sessionID`.
- `step_finish` events carry token counts and cost:
  `input`, `output`, `reasoning`, `cache.read`, `cache.write`.
- `session export --sanitize` is available for best-effort session artifacts.
- `--standalone` is mandatory: otherwise the agent may run in a shared
  background OpenCode server, outside the supervisor process group.

Reasoning is the documented OpenCode model **variant** suffix
(`provider/model#variant`). Jarvis Core does not invent a separate reasoning flag.

The allowlist is exact (`JARVIS_OPENCODE_ALLOWED_MODELS`). A task cannot select an
arbitrary provider or model. Multiple providers are supported by one adapter:
`opencode`, `opencode-go`, `alibaba-token-plan`, etc. Limits are reported per
provider/subscription and never merged.

## 2. Process model

```text
Dots / MCP client
      │  start_agent_task (returns immediately)
      ▼
MCP service (jarvis-core.service)
      │  INSERT agent_tasks(status='queued')
      ▼
SQLite (WAL)
      ▲
      │  claim queued task, heartbeat, finalize
Supervisor process (jarvis-core-supervisor.service)
      │
      ├── git worktree under JARVIS_WORKTREES_ROOT
      ├── subprocess.Popen(..., start_new_session=True)
      │      └── opencode run --standalone ...
      │            └── provider/model
      ├── stdout.log / stderr.log / session.json
      └── EventService outbox → signed webhook
```

The MCP process never owns the agent process. Closing the MCP HTTP connection,
ending a Dots dialog, restarting the MCP service, or restarting ChatGPT does not
stop the supervisor.

### Supervisor guarantees

- The supervisor is a separate systemd unit and a separate process.
- A file lock (`supervisor.lock`) prevents duplicate supervisors.
- Task state, PID/PGID, workdir, logs, heartbeat, and metrics are persisted in
  SQLite.
- SIGTERM/SIGINT: the supervisor terminates the whole child process group
  (SIGTERM, then SIGKILL after grace), marks the task `interrupted`, persists
  metrics, and emits the terminal event.
- If the supervisor is killed, the next start scans `starting`/`running` rows,
  kills any surviving process group, marks the task `interrupted`, and emits the
  event once. It does **not** automatically retry.
- Timeout: process group termination, status `failed`, reason `timeout`.
- Memory overshoot: status `failed`, reason `memory_limit`.
- Cancellation: MCP sets `cancel_requested`; the supervisor terminates the tree
  and records `cancelled`.
- A process that exits non-zero is `failed` with `exit_nonzero`; exit zero is
  `completed` with `exit_0`.
- Unknown outcome after a crash must be `interrupted`, never `completed`.

## 3. Isolation and resource budget

- Service users: `jarvis-core`, never `jarvis`; no access to `/home/jarvis`,
  GitHub credentials, SSH keys, or the user's OpenCode auth.
- OpenCode runs with a minimal sanitized environment (no `JARVIS_*` secrets,
  no GitHub/OpenAI tokens from the service env).
- Projects are restricted to `JARVIS_PROJECTS_ROOT`; the MCP accepts only a
  project **name**, never a path.
- Every task gets an isolated git worktree under `JARVIS_WORKTREES_ROOT`.
- The supervisor unit has one shared cgroup limit: `MemoryMax=2G`,
  `CPUQuota=200%`. This is not copied per agent.
- Initial concurrency: 1 (`JARVIS_AGENT_MAX_CONCURRENCY`). The supervisor is
  written for a configurable pool; future increases share the same cgroup.
- CPU affinity pins the child tree to at most two CPUs; RSS is sampled across
  all active process trees, and total overshoot kills the violating tasks.
- `MemoryMax`/`CPUQuota` are the hard production boundary. The RSS monitor is a
  secondary in-process guard.
- Large logs remain on disk and are fetched in bounded chunks; they are never
  embedded in webhooks.

## 4. Task inputs

`start_agent_task` accepts:

| Field | Meaning |
| --- | --- |
| `project` | Allowlisted project name |
| `executor` | `opencode` |
| `model` | Exact allowed `provider/model` |
| `reasoning` | Optional OpenCode variant suffix |
| `prompt` | Technical specification, max 64 KiB |
| `timeout_seconds` | Bounded task timeout |
| `task_id` | Optional idempotency key; same input returns the same task |
| `branch` | Optional new branch name for the isolated worktree |
| `worktree` | Optional human label; the physical path is derived from task ID |

The tool never accepts a path, shell command, SSH target, or arbitrary CLI flag.

## 5. MCP tools

Read-only:

- `list_agent_executors`
- `list_agent_models`
- `get_agent_task_status`
- `get_agent_task_result`
- `get_agent_task_log`
- `list_active_agent_tasks`
- `get_agent_limits`

Write:

- `start_agent_task`
- `cancel_agent_task`

`start_agent_task` returns immediately with `task_id`, `run_id`, and status
`queued`. Poll status or rely on native events.

## 6. Events

| Task status | Event |
| --- | --- |
| running | `task.started` |
| completed | `task.completed` |
| failed | `task.failed` |
| cancelled | `task.cancelled` |
| interrupted | `task.interrupted` |

Terminal payloads include stable `task_id`, `run_id`, `executor`, `provider`,
`subscription`, `model`, `reasoning`, `session_id`, `started_at`, `finished_at`,
`duration_ms`, `exit_code`, `result_available`, `stop_reason`, `usage`, and
`resource_usage`. Large logs/results are not included.

Delivery remains the existing MCP Events webhook outbox: idempotent event IDs,
retry/backoff, restart recovery, subscription TTL, and no polling fallback.

## 7. Metrics

SQLite `agent_tasks.metrics_json` is the source of truth for local runs:

- provider, subscription, exact model;
- requested reasoning (actual reasoning is `unknown` unless the CLI exposes it);
- task/run/session IDs;
- UTC start/finish, duration, active time;
- token counts and cost when present in OpenCode JSONL, then corrected from
  `session export --sanitize` when available;
- requested model/reasoning and actual provider/model/variant from session export;
  mismatches are recorded as `model_mismatch`, never hidden;
- CPU peak, RSS peak, disk usage;
- exit code, stop reason, attempts/retries;
- provider limit status (per provider, never merged).

Missing values are `null` with the key listed in `unknown_metrics`; they are
never silently replaced with zero.

## 8. Adding another executor

Implement the same supervisor contract:

1. Build a fixed argv/env from validated task fields.
2. Run with `start_new_session=True` and sanitized environment.
3. Write stdout/stderr to the task artifact directory.
4. Never accept arbitrary commands or paths from MCP.
5. Report a stable session identifier and structured metrics if available.
6. Map exit/kill/timeout to a stop reason and terminal status.
7. Use the same AgentRepository/outbox so events and recovery stay identical.

Future adapters: Codex CLI, Antigravity via an officially supported automation
interface, Alibaba Model Studio API, and others. Each must be checked against its
provider terms; no modified clients, quota bypasses, or hidden provider
substitution.