# Deployment guide (manual)

Nothing in this directory is installed automatically. The agent must not modify
`/etc/nginx`, `/etc/systemd`, firewall rules, or the running host. Use these
files for a reviewed manual deployment.

## 1. Dedicated user and directories

```bash
# Run as a human administrator with the appropriate privileges, not via AI.
sudo useradd --system --home /opt/jarvis-core --shell /usr/sbin/nologin jarvis-core
sudo install -d -o jarvis-core -g jarvis-core -m 0750 /opt/jarvis-core
sudo install -d -o jarvis-core -g jarvis-core -m 0700 /var/lib/jarvis-core
sudo install -d -o root -g jarvis-core -m 0750 /etc/jarvis-core
```

Place the repository at `/opt/jarvis-core`, create `.venv` as `jarvis-core`,
and install the project there. Do not reuse a virtualenv from another user.

```bash
sudo -u jarvis-core python3 -m venv /opt/jarvis-core/.venv
sudo -u jarvis-core /opt/jarvis-core/.venv/bin/pip install /opt/jarvis-core
```

## 2. Owner password and environment

```bash
/opt/jarvis-core/.venv/bin/jarvis-core hash-password
```

Copy `systemd/jarvis-core.env.example` to `/etc/jarvis-core/jarvis.env`, replace
the placeholder hash, and lock permissions:

```bash
sudo install -o root -g jarvis-core -m 0600 \
  deploy/systemd/jarvis-core.env.example /etc/jarvis-core/jarvis.env
sudoedit /etc/jarvis-core/jarvis.env
```

`JARVIS_PUBLIC_BASE_URL` must be `https://jarvis.beykus.fun`.
`JARVIS_AUTH_MODE=oauth` is mandatory for any public hostname.

## 3. systemd

Review and install `systemd/jarvis-core.service.example` as
`/etc/systemd/system/jarvis-core.service`:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now jarvis-core
sudo systemctl status jarvis-core
```

The service:
- runs as `jarvis-core`, not root;
- binds only `127.0.0.1:8765`;
- writes only `/var/lib/jarvis-core`;
- has no Linux capabilities, a private tmp/dev environment, read-only system
  paths, and memory/CPU/task limits.

On systemd older than 247, remove `ProtectProc=` and `ProcSubset=`. Verify the
unit on the target host before enabling it.

If the code is not under `/opt/jarvis-core`, update `WorkingDirectory` and
`ExecStart`. If you use a different state directory, update both
`JARVIS_DATA_DIR`, `ReadWritePaths`, and `StateDirectory`.

## 3a. OpenCode CLI for `jarvis-core`

Install OpenCode under the dedicated account, never as `jarvis` and never by
copying `/home/jarvis/.local/share/opencode` or credentials:

```bash
sudo install -d -o jarvis-core -g jarvis-core -m 0700 /var/lib/jarvis-core/home
sudo -u jarvis-core env HOME=/var/lib/jarvis-core/home   /opt/opencode/bin/opencode auth login
sudo -u jarvis-core env HOME=/var/lib/jarvis-core/home   /opt/opencode/bin/opencode models
```

Set `JARVIS_OPENCODE_BIN` to the verified binary and keep
`JARVIS_OPENCODE_ALLOWED_MODELS` as an exact allowlist. The default example uses
the free `opencode/deepseek-v4.1-flash-free`. Add paid/provider models only after
confirming that the provider and tariff permit automated execution. Do not run a
paid task during installation without owner approval.

Projects must be git repositories directly under `JARVIS_PROJECTS_ROOT`, owned by
`jarvis-core`. The supervisor creates isolated worktrees under
`JARVIS_WORKTREES_ROOT`; it needs write access to the project's `.git` metadata.

## 3b. Agent supervisor

Review and install `systemd/jarvis-core-supervisor.service.example` as
`/etc/systemd/system/jarvis-core-supervisor.service`.

This unit is deliberately separate from `jarvis-core.service`:

- an MCP restart cannot kill an active agent;
- the supervisor continues independently if the HTTP request/Dots dialog ends;
- `MemoryMax=2G` and `CPUQuota=200%` are **total** for the supervisor cgroup;
- concurrency is `JARVIS_AGENT_MAX_CONCURRENCY` (start with `1`);
- the supervisor applies CPU affinity and monitors aggregate RSS as a secondary
  guard; systemd cgroup limits are the hard boundary.

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now jarvis-core-supervisor
sudo systemctl status jarvis-core-supervisor
```

Verify with MCP tools `list_agent_executors`, `get_agent_limits`, then a free
model smoke task only if the owner has approved it. Do not run paid tasks during
deployment.

## 4. Nginx

Review `nginx/jarvis.beykus.fun.conf.example` against the existing
`/etc/nginx/sites-available/jarvis.conf`. Merge rather than blindly overwrite.
Verify certificate paths, then:

```bash
sudo nginx -t
sudo systemctl reload nginx
```

If the host has no IPv6, remove the `listen [::]:...` lines. On newer Nginx,
`http2 on;` can replace the `http2` parameter of `listen`. The
`limit_req_zone` directives are valid because Debian/Ubuntu includes
`sites-enabled/*` inside the `http{}` context; adjust if your layout differs.

Required behavior:
- `Host` is forwarded as `jarvis.beykus.fun`;
- `X-Forwarded-Proto` is `https`;
- `/mcp`, `/.well-known/oauth-authorization-server`,
  `/.well-known/oauth-protected-resource` (root), `/.well-known/oauth-protected-resource/mcp`,
  `/authorize`, `/token`,
  `/register`, `/revoke`, `/oauth/` reach `127.0.0.1:8765`;
- ACME challenge paths are not intercepted by the OAuth proxy rules;
- arbitrary paths return 404;
- proxy buffering is off and read timeouts are long enough for SSE;
- auth endpoints have rate limits.

## 5. OAuth smoke test

After reload:

```bash
curl -i https://jarvis.beykus.fun/.well-known/oauth-protected-resource/mcp
curl -i https://jarvis.beykus.fun/.well-known/oauth-authorization-server
curl -i -X POST https://jarvis.beykus.fun/mcp \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json' \
  -H 'Mcp-Protocol-Version: 2026-07-28' \
  -H 'Mcp-Method: server/discover' \
  -d '{"jsonrpc":"2.0","id":1,"method":"server/discover","params":{"_meta":{"io.modelcontextprotocol/protocolVersion":"2026-07-28","io.modelcontextprotocol/clientCapabilities":{}}}}'
```

Expected: metadata is public, `/mcp` without a token returns 401 with
`WWW-Authenticate` pointing to the protected-resource metadata.

Then connect a client that supports OAuth 2.1 with PKCE and complete the owner
password page. Verify tool calls, `task.completed` subscription, and webhook
delivery.

## 6. Operations

- Back up `/var/lib/jarvis-core/jarvis.db` and `secrets.key` together. Losing the
  key makes stored webhook secrets unreadable. For a consistent backup, stop the
  service first or use SQLite's `.backup` command (WAL mode).
- Rotate the owner password by generating a new hash and restarting the
  service; existing OAuth tokens remain valid until expiry unless revoked.
- Revoke a client's tokens through `/revoke`; to invalidate everything, delete
  its rows from the `oauth_*` tables in a controlled maintenance window.
- Keep `JARVIS_ALLOW_LOOPBACK_HTTP_WEBHOOKS=0` in production. OpenAI callbacks
  must be HTTPS.
- Agent stdout/stderr/session artifacts live under
  `/var/lib/jarvis-core/agent-tasks`; they are never embedded in webhook payloads.
- Provider quotas are not merged in `get_agent_limits`; unknown quota is reported
  as unknown.
- Jarvis Core is an execution layer only. It does not own Google Sheets/Google
  API or global orchestration decisions.

See `UPGRADE-0.2.md` for a safe backup/rollback update procedure.
- Do not expose port 8765 directly. The app is bound to loopback, and the OAuth
  issuer/resource URLs assume the public HTTPS origin.