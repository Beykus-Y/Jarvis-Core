# Roadmap Jarvis Core

Jarvis Core is the execution layer. The external Jarvis orchestrator (ChatGPT
Dots) owns model selection, task distribution, retries, quality decisions, the
global task journal, and any Google Sheets integration. Jarvis Core owns local
process execution, isolation, resources, technical metrics, local SQLite results,
and MCP Events.

## Current: 0.2 — first real executor

Implemented:

- OAuth 2.1 + DCR + PKCE + scope enforcement and Edge-compatible login CSP/303;
- MCP 2.0 `2026-07-28` and legacy initialize;
- `events` capability and webhook-only MCP Events;
- independent control supervisor + isolated executor worker under `jarvis-exec`
  (worker cannot read SQLite/secrets/control env);
- OpenCode CLI v2.4.4 adapter (multi-provider allowlist, streaming JSONL metrics,
  separate cache read/write, session export);
- provider usage limits before/after via the verified OpenCode endpoint;
- isolated git worktrees, branch selection, heartbeat, timeout, cancellation,
  process-tree termination, logs, session export;
- lifecycle events `task.started`, `task.completed`, `task.failed`,
  `task.cancelled`, `task.interrupted`;
- structured technical metrics: provider/subscription/model, task/run/session
  IDs, tokens/cost when available, CPU/RAM peak, disk, exit code, stop reason;
- one shared system `jarvisworkers.slice` resource boundary: 2 CPU / 2 GiB,
  concurrency 1 (user-manager slice is separate);
- 68 automated tests (including real HTTP OAuth, native webhook delivery,
  parallel completion, crash recovery, timeout, and process-tree cancel).

Not in scope: Google Sheets/Google API, autonomous orchestration, arbitrary
Bash/SSH from public MCP, hidden provider substitution, quota bypasses.

## 0.3 — More providers and operations

- Additional adapters: Codex CLI, Antigravity via an officially supported
  automation interface, Alibaba Model Studio API, only after terms review;
- per-provider quota discovery where the vendor exposes it;
- queue priorities and configurable concurrency within the same total cgroup;
- delivery retry/backoff tuning and dead-letter inspection;
- richer audit log for supervisor and authentication events;
- multi-tenant principals and per-owner task isolation.

## 0.4 — Scale and observability

- PostgreSQL / shared lease for multiple supervisor replicas;
- cursor replay and retention windows for events;
- Prometheus/OpenTelemetry metrics and alerting;
- structured logs with run/task/session correlation;
- load tests and resource-limit verification on the production panel.

## 0.5 — Production operations

- backup/restore drills;
- key rotation;
- blue/green or staged deployment;
- incident runbooks;
- external security review;
- release publication only after explicit owner approval.

## Provider rules

OpenCode Free, OpenCode Go, Alibaba Token Plan and any future provider must be
used only under their current terms. Automated execution must be explicitly
allowed. No modified clients, quota bypasses, hidden provider substitution, or
reuse of another user's credentials.

Limits from different providers/subscriptions are never merged. Shared quotas
are represented as a shared group only when the provider actually defines them.