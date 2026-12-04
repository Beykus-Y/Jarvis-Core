# Safe production upgrade to 0.2 (manual)

This procedure is for a human administrator. Jarvis Core does not update the
production host, Nginx, firewall, systemd, or credentials automatically. Do not
run real paid agent tasks during the upgrade without explicit owner approval.

Deploy only the reviewed 0.2 release candidate commit/tag from `DEV` or from
`main` after the PR is merged. Do not deploy the old `main` commit, which
predates the Edge OAuth hotfix and would overwrite it.

## 1. Freeze and back up

```bash
sudo systemctl stop jarvis-core-supervisor || true
sudo systemctl stop jarvis-core

BACKUP=/var/backups/jarvis-core/$(date -u +%Y%m%dT%H%M%SZ)
sudo install -d -m 0700 "$BACKUP"
sudo sqlite3 /var/lib/jarvis-core/jarvis.db ".backup '$BACKUP/jarvis.db'"
sudo cp -a /var/lib/jarvis-core/secrets.key "$BACKUP/secrets.key"
sudo cp -a /etc/jarvis-core/jarvis.env "$BACKUP/jarvis.env"
sudo chmod 0600 "$BACKUP"/*
```

The DB and `secrets.key` must be backed up together. A DB backup without the key
cannot decrypt OAuth client secrets or webhook secrets.

## 2. Install the release candidate

Keep the previous `/opt/jarvis-core` release directory (or a copy) for rollback.
Install the new source into the existing venv as `jarvis-core`:

```bash
sudo systemctl status jarvis-core --no-pager
sudo -u jarvis-core /opt/jarvis-core/.venv/bin/pip install /opt/jarvis-core
```

The SQLite schema migrates v3 → v4 on the first open. There is no automatic
down-migration; rollback restores the backup.

## 3. Validate configuration before starting

```bash
sudo -u jarvis-core env HOME=/var/lib/jarvis-core/home \
  /opt/jarvis-core/.venv/bin/jarvis-core init-db --data-dir /var/lib/jarvis-core
```

The service environment (including OAuth/public URL) is loaded by systemd from
`/etc/jarvis-core/jarvis.env`; do not print that file because it contains the
owner password hash.

Confirm:
- `auth_mode=oauth`;
- `public_mcp_url=https://jarvis.beykus.fun/mcp`;
- projects root exists and is a git repository allowlist;
- `JARVIS_OPENCODE_BIN` is executable by `jarvis-core`;
- allowed models are exact and permitted by the provider/tariff.

## 4. Start supervisor, then MCP

```bash
sudo systemctl daemon-reload
sudo systemctl start jarvis-core-supervisor
sudo systemctl status jarvis-core-supervisor --no-pager
sudo systemctl start jarvis-core
sudo systemctl status jarvis-core --no-pager
```

Check logs:

```bash
sudo journalctl -u jarvis-core-supervisor -n 100 --no-pager
sudo journalctl -u jarvis-core -n 100 --no-pager
```

## 5. Verify without paid tasks

```bash
curl -s https://jarvis.beykus.fun/.well-known/oauth-protected-resource/mcp | jq
curl -s https://jarvis.beykus.fun/.well-known/oauth-authorization-server | jq
```

Then through an authenticated MCP client:

1. `list_agent_executors` — OpenCode available and version reported.
2. `get_agent_limits` — shared 2 CPU / 2 GiB, concurrency 1, providers separate.
3. `start_agent_task` with the free allowlisted model only if the owner approved
   a smoke task.
4. `get_agent_task_status` / `get_agent_task_result` / `get_agent_task_log`.
5. Confirm `task.started` and `task.completed` arrive as native webhooks.
6. Confirm Edge OAuth login still redirects: login page CSP contains exactly
   `https://chatgpt.com/connector_platform_oauth_redirect`, and successful
   `/oauth/login` returns `303`.

## 6. Rollback

```bash
sudo systemctl stop jarvis-core-supervisor || true
sudo systemctl stop jarvis-core
sudo cp -a /var/backups/jarvis-core/<BACKUP>/jarvis.db /var/lib/jarvis-core/jarvis.db
sudo cp -a /var/backups/jarvis-core/<BACKUP>/secrets.key /var/lib/jarvis-core/secrets.key
sudo chown jarvis-core:jarvis-core /var/lib/jarvis-core/jarvis.db /var/lib/jarvis-core/secrets.key
sudo chmod 0600 /var/lib/jarvis-core/jarvis.db /var/lib/jarvis-core/secrets.key
# Restore the previous /opt/jarvis-core release directory, then:
sudo systemctl start jarvis-core
```

If the previous release did not have the supervisor unit, do not start it.

## 7. Post-upgrade checks

- No active task remains `starting`/`running` without a live supervisor.
- `task.started`/terminal events are delivered once; retry remains webhook-based.
- No credentials, prompts, or tokens appear in Nginx access logs.
- Resource cgroup shows the supervisor total near the 2 GiB / 2 CPU budget.
- The new OAuth CSP/303 hotfix is present in the deployed file (`auth.py`).
- Database backup and key backup are stored together, offline from the repo.