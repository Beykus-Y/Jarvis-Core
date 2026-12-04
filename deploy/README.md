# Deployment guide (manual)

Nothing in this directory is installed automatically. The agent must not modify
`/etc/nginx`, `/etc/systemd`, firewall rules, or the running host. Use these files
for a reviewed manual deployment. Real paid agent tasks require explicit owner
approval.

Architecture:
- `jarvis-core` (MCP) — public control API, loopback only.
- `jarvis-core-supervisor` (control, `jarvis-core`) — SQLite, events, worktree
  and task-spec preparation.
- `jarvis-core-worker` (`jarvis-exec`) — isolated OpenCode execution. It never
  receives the control SQLite path, `secrets.key`, OAuth env, or webhook secrets.
- `jarvisworkers.slice` — one shared 2 CPU / 2 GiB budget for old and new
  executors. Do not create a second per-worker budget.

## 1. Accounts and directories

```bash
sudo groupadd --system jarvis-worker
sudo useradd --system --gid jarvis-worker --home /var/lib/jarvis-worker/home \
  --shell /usr/sbin/nologin jarvis-exec
sudo usermod -aG jarvis-worker jarvis-core

# Control state: SQLite, secrets.key, OAuth data. Worker must not traverse it.
sudo install -d -o jarvis-core -g jarvis-core -m 0700 /var/lib/jarvis-core

# Shared worker root: control and worker both need access; group owns the files.
sudo install -d -o jarvis-exec -g jarvis-worker -m 2770 \
  /var/lib/jarvis-worker \
  /var/lib/jarvis-worker/tasks \
  /var/lib/jarvis-worker/worktrees \
  /var/lib/jarvis-worker/projects

# Agent-only HOME: OpenCode auth/config. Do not share it with control.
sudo install -d -o jarvis-exec -g jarvis-exec -m 0700 /var/lib/jarvis-worker/home
```

Project repositories must be git roots directly under
`/var/lib/jarvis-worker/projects`, owned by `jarvis-core:jarvis-worker` or at
least group-writable including `.git` if the agent should commit. Do not place
projects under `/var/lib/jarvis-core`; the worker cannot traverse that directory.

Negative checks:

```bash
sudo -u jarvis-core test ! -r /var/lib/jarvis-worker/home/.config/opencode/auth.json
sudo -u jarvis-exec test ! -r /var/lib/jarvis-core/jarvis.db
sudo -u jarvis-exec test ! -r /var/lib/jarvis-core/secrets.key
```

## 2. Release install (atomic)

Build each release in its own directory; do not run `pip install` as
`jarvis-core` into a root-owned `/opt` tree.

```bash
RELEASE=/opt/jarvis-core-0.2.0-rc2
sudo install -d -o root -g root -m 0755 "$RELEASE"
sudo rsync -a --exclude .git --exclude .venv ./ "$RELEASE"/
sudo python3 -m venv "$RELEASE/.venv"
sudo "$RELEASE/.venv/bin/pip" install --no-cache-dir "$RELEASE"
sudo "$RELEASE/.venv/bin/pip" check
sudo -u jarvis-core "$RELEASE/.venv/bin/jarvis-core" --version
```

Switch only after backup and verification:

```bash
sudo ln -sfn "$RELEASE" /opt/jarvis-core-current
```

The systemd examples use `/opt/jarvis-core-current`, so the switch is atomic.
Keep the previous release directory until the new version is verified.

## 3. Control environment

Copy `systemd/jarvis-core.env.example` to `/etc/jarvis-core/jarvis.env`, set the
owner password hash, and keep it root-owned mode 0600. It contains control-plane
secrets and must never be used by the worker.

Required for public deployment:

```text
JARVIS_WORKER_ROOT=/var/lib/jarvis-worker
JARVIS_EXECUTOR_USER=jarvis-exec
JARVIS_EXECUTOR_GROUP=jarvis-worker
JARVIS_PROJECTS_ROOT=/var/lib/jarvis-worker/projects
JARVIS_WORKTREES_ROOT=/var/lib/jarvis-worker/worktrees
JARVIS_ARTIFACTS_ROOT=/var/lib/jarvis-worker/tasks
```

`JARVIS_PUBLIC_BASE_URL` must be `https://jarvis.beykus.fun`.
`JARVIS_AUTH_MODE=oauth` is mandatory for a public hostname.

## 4. Worker environment and OpenCode

The worker has its own `/etc/jarvis-worker/worker.env`, mode 0600, based on
`systemd/jarvis-worker.env.example`. It contains no control secrets.

Install OpenCode and authenticate it only as `jarvis-exec` with the worker HOME:

```bash
sudo install -d -o jarvis-exec -g jarvis-exec -m 0700 /var/lib/jarvis-worker/home
sudo -u jarvis-exec env HOME=/var/lib/jarvis-worker/home \
  /opt/opencode/bin/opencode auth login
sudo -u jarvis-exec env HOME=/var/lib/jarvis-worker/home \
  /opt/opencode/bin/opencode models
```

Never copy `/home/jarvis/.local/share/opencode` or the user's provider
credentials. Keep `JARVIS_OPENCODE_ALLOWED_MODELS` as an exact allowlist; the
default example uses the free `opencode/deepseek-v4.1-flash-free`. Add paid
models only after confirming the provider/tariff permits automated execution.

## 5. Shared resource slice

Verify the existing slice already owns the shared budget:

```bash
systemctl show jarvisworkers.slice -p MemoryMax -p CPUQuota
```

Expected: `MemoryMax=2G`, `CPUQuota=200%`. If it is missing or has different
limits, merge `systemd/jarvisworkers.slice.example` manually. Put every old and
new executor unit into `jarvisworkers.slice`; do not add `MemoryMax=2G` or
`CPUQuota=200%` to each worker service. The control supervisor is not in this
slice and has only a small control-plane budget.

## 6. systemd

Review and install:

- `systemd/jarvis-core.service.example` → `/etc/systemd/system/jarvis-core.service`
- `systemd/jarvis-core-supervisor.service.example` → `/etc/systemd/system/jarvis-core-supervisor.service`
- `systemd/jarvis-core-worker.service.example` → `/etc/systemd/system/jarvis-core-worker.service`

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now jarvis-core-worker
sudo systemctl enable --now jarvis-core-supervisor
sudo systemctl enable --now jarvis-core
sudo systemctl status jarvis-core-worker jarvis-core-supervisor jarvis-core --no-pager
```

If the host has no IPv6, remove the IPv6 listen lines from Nginx only.

## 7. Nginx

Review `nginx/jarvis.beykus.fun.conf.example` against the existing
`/etc/nginx/sites-available/jarvis.conf`, verify certificate paths, then:

```bash
sudo nginx -t
sudo systemctl reload nginx
```

Required behavior:
- `Host` forwarded as `jarvis.beykus.fun`;
- `X-Forwarded-Proto: https`;
- `/mcp`, `/.well-known/oauth-authorization-server`,
  `/.well-known/oauth-protected-resource` (root),
  `/.well-known/oauth-protected-resource/mcp`, `/authorize`, `/token`,
  `/register`, `/revoke`, `/oauth/` reach `127.0.0.1:8765`;
- ACME challenge paths remain under certbot's existing handling;
- arbitrary paths return 404;
- proxy buffering is off and read timeouts are long enough for SSE.

## 8. OAuth smoke test

```bash
curl -i https://jarvis.beykus.fun/.well-known/oauth-protected-resource/mcp
curl -i https://jarvis.beykus.fun/.well-known/oauth-authorization-server
curl -i https://jarvis.beykus.fun/mcp \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json' \
  -H 'Mcp-Protocol-Version: 2026-07-28' \
  -H 'Mcp-Method: server/discover' \
  -d '{"jsonrpc":"2.0","id":1,"method":"server/discover","params":{"_meta":{"io.modelcontextprotocol/protocolVersion":"2026-07-28","io.modelcontextprotocol/clientCapabilities":{}}}}'
```

Expected: metadata public; `/mcp` without a token returns 401 with
`WWW-Authenticate` pointing to protected-resource metadata.

Then use an authenticated MCP client:

1. `list_agent_executors` — isolation mode `separate-worker`.
2. `get_agent_limits` — shared 2 CPU / 2 GiB, concurrency 1, providers separate.
3. Start a **free-model** smoke task only if the owner approved it.
4. `get_agent_task_status` / `get_agent_task_result` / `get_agent_task_log`.
5. Confirm `task.started` and `task.completed` arrive as native webhooks.
6. Confirm Edge OAuth login: CSP `form-action` contains exactly the ChatGPT
   connector URL, and successful `/oauth/login` returns `303`.

## 9. Operations

- Back up `/var/lib/jarvis-core/jarvis.db` and `secrets.key` together. For a
  consistent backup, stop services or use SQLite `.backup` (WAL mode).
- Back up the worker root separately; it contains worktrees and artifacts, not
  control credentials.
- Keep `/etc/jarvis-core/jarvis.env` and `/etc/jarvis-worker/worker.env`
  separate. Never copy control env into the worker.
- Rotate the owner password by replacing the hash in the control env and
  restarting MCP/supervisor; existing OAuth tokens remain valid until expiry.
- Preserve the `oauth_*` tables and `secrets.key` during upgrades. Schema
  migration is additive; rollback restores the DB/key backup.
- Do not put `MemoryMax=2G`/`CPUQuota=200%` on each worker service.
- Worktrees/artifacts are retained for inspection; cleanup is a later stage.

See `UPGRADE-0.2.md` for the exact backup, migration, atomic switch and rollback
procedure.