# Safe production upgrade to 0.2.0-rc2 (manual)

Human administrator procedure. Jarvis Core does not update the host, Nginx,
firewall, systemd, or credentials automatically. Do not run real paid agent
tasks during the upgrade without explicit owner approval.

Deploy only the reviewed `v0.2.0-rc2` tag from `DEV`, or from `main` after the PR
is merged. Do not deploy the old `main` commit: it predates the Edge OAuth
hotfix and the executor UID isolation.

The upgrade preserves the existing SQLite database, `oauth_clients`, access and
refresh tokens, OAuth password, and `secrets.key`. No plugin reconnect is needed
unless a separate scope change is made.

## 1. Freeze services and back up

```bash
sudo systemctl stop jarvis-core jarvis-core-supervisor jarvis-core-worker || true

BACKUP=/var/backups/jarvis-core/$(date -u +%Y%m%dT%H%M%SZ)
sudo install -d -o root -g root -m 0700 "$BACKUP"
sudo sqlite3 /var/lib/jarvis-core/jarvis.db ".backup '$BACKUP/jarvis.db'"
sudo cp -a /var/lib/jarvis-core/secrets.key "$BACKUP/secrets.key"
sudo cp -a /etc/jarvis-core/jarvis.env "$BACKUP/jarvis-control.env"
if [ -f /etc/jarvis-worker/worker.env ]; then
  sudo cp -a /etc/jarvis-worker/worker.env "$BACKUP/jarvis-worker.env"
fi
sudo sha256sum "$BACKUP"/* | sudo tee "$BACKUP/SHA256SUMS"
```

DB and `secrets.key` must be backed up together. A DB backup without the key
cannot decrypt OAuth client secrets or webhook secrets.

## 2. Install a new release directory

Do not `pip install` as `jarvis-core` into the root-owned `/opt` tree. Build a
root-owned, read-only release and switch a symlink atomically.

```bash
RELEASE=/opt/jarvis-core-0.2.0-rc2
sudo install -d -o root -g root -m 0755 "$RELEASE"
sudo rsync -a --exclude .git --exclude .venv ./ "$RELEASE"/
sudo python3 -m venv "$RELEASE/.venv"
sudo "$RELEASE/.venv/bin/pip" install --no-cache-dir "$RELEASE"
sudo "$RELEASE/.venv/bin/pip" check
sudo "$RELEASE/.venv/bin/jarvis-core" --version
```

Expected version: `0.2.0`.

## 3. Prepare isolated worker identity and directories

This is a one-time step if the accounts/directories do not exist yet:

```bash
sudo groupadd --system jarvis-worker 2>/dev/null || true
sudo useradd --system --gid jarvis-worker --home /var/lib/jarvis-worker/home \
  --shell /usr/sbin/nologin jarvis-exec 2>/dev/null || true
sudo usermod -aG jarvis-worker jarvis-core

sudo install -d -o jarvis-core -g jarvis-core -m 0700 /var/lib/jarvis-core
sudo install -d -o jarvis-exec -g jarvis-worker -m 2770 \
  /var/lib/jarvis-worker /var/lib/jarvis-worker/tasks \
  /var/lib/jarvis-worker/worktrees /var/lib/jarvis-worker/projects
sudo install -d -o jarvis-exec -g jarvis-exec -m 0700 /var/lib/jarvis-worker/home
```

Keep `/etc/jarvis-core/jarvis.env` (control) and
`/etc/jarvis-worker/worker.env` (worker) separate. The worker env must not contain
`JARVIS_DATA_DIR`, `JARVIS_DB_PATH`, `JARVIS_OAUTH_PASSWORD_HASH`, or webhook
secrets.

Negative checks that must fail:

```bash
sudo -u jarvis-exec test ! -r /var/lib/jarvis-core/jarvis.db
sudo -u jarvis-exec test ! -r /var/lib/jarvis-core/secrets.key
sudo -u jarvis-exec test ! -r /etc/jarvis-core/jarvis.env
sudo -u jarvis-core test ! -r /var/lib/jarvis-worker/home/.config/opencode/auth.json
```

## 4. Verify the shared resource budget

The existing `jarvisworkers.slice` is the only owner of the worker budget:

```bash
systemctl show jarvisworkers.slice -p MemoryMax -p CPUQuota
```

Expected `MemoryMax=2G`, `CPUQuota=200%`. If the old executor is already in the
slice, the new worker joins the same slice; do not add a second 2G/200% limit to
the new service. If limits are absent, merge
`deploy/systemd/jarvisworkers.slice.example` manually.

## 5. Migrate the DB (additive v3 → v4)

The new binary migrates the existing DB in place on first open. Run the schema
check/initialization as `jarvis-core` before switching services:

```bash
sudo -u jarvis-core "$RELEASE/.venv/bin/jarvis-core" \
  init-db --data-dir /var/lib/jarvis-core
sqlite3 /var/lib/jarvis-core/jarvis.db 'PRAGMA user_version;'
```

Expected schema version: `4`. Existing `oauth_*`, `subscriptions`, and token
rows are preserved; the migration only adds agent tables.

## 6. Switch and start

```bash
sudo ln -sfn "$RELEASE" /opt/jarvis-core-current
sudo systemctl daemon-reload
sudo systemctl start jarvis-core-worker
sudo systemctl start jarvis-core-supervisor
sudo systemctl start jarvis-core
sudo systemctl status jarvis-core-worker jarvis-core-supervisor jarvis-core --no-pager
```

Start order matters only for readiness: worker first, then supervisor, then MCP.
The control supervisor independently recovers queued tasks and events.

Check logs:

```bash
sudo journalctl -u jarvis-core-worker -n 100 --no-pager
sudo journalctl -u jarvis-core-supervisor -n 100 --no-pager
sudo journalctl -u jarvis-core -n 100 --no-pager
```

## 7. Verify without paid tasks

```bash
curl -s https://jarvis.beykus.fun/.well-known/oauth-protected-resource/mcp | jq
curl -s https://jarvis.beykus.fun/.well-known/oauth-authorization-server | jq
```

With an authenticated MCP client:

1. `list_agent_executors` — `isolation.mode=separate-worker`, executor available.
2. `get_agent_limits` — 2 CPU / 2 GiB shared, concurrency 1, providers separate.
3. Start a **free allowlisted model** smoke task only with owner approval.
4. Verify status/result/log retrieval.
5. Verify native `task.started`/terminal webhook delivery.
6. Verify Edge OAuth: login CSP contains only the exact ChatGPT callback and
   successful `/oauth/login` returns `303`.

Negative verification on the host:

```bash
sudo -u jarvis-exec test ! -r /var/lib/jarvis-core/jarvis.db
sudo -u jarvis-exec test ! -r /var/lib/jarvis-core/secrets.key
```

## 8. Rollback

Stop services, restore the prior DB/key and symlink, then start the prior release:

```bash
sudo systemctl stop jarvis-core jarvis-core-supervisor jarvis-core-worker || true
sudo cp -a "$BACKUP/jarvis.db" /var/lib/jarvis-core/jarvis.db
sudo cp -a "$BACKUP/secrets.key" /var/lib/jarvis-core/secrets.key
sudo chown jarvis-core:jarvis-core /var/lib/jarvis-core/jarvis.db /var/lib/jarvis-core/secrets.key
sudo chmod 0600 /var/lib/jarvis-core/jarvis.db /var/lib/jarvis-core/secrets.key
sudo ln -sfn /opt/jarvis-core-<previous-release> /opt/jarvis-core-current
sudo systemctl daemon-reload
sudo systemctl start jarvis-core-worker
sudo systemctl start jarvis-core-supervisor
sudo systemctl start jarvis-core
```

There is no down-migration for schema v4; restoring the DB backup is the rollback
path. If the previous release did not have a worker service, do not start it.

## 9. Post-upgrade checks

- Existing OAuth clients/tokens remain valid; no plugin reconnection is expected.
- Worker cannot read control SQLite, `secrets.key`, control env, or worker HOME
  credentials are not readable by control.
- `jarvisworkers.slice` shows one shared budget, not per-agent 2G/200% units.
- `task.started`/terminal events are delivered once; retry remains webhook-based.
- Large logs/artifacts stay on disk and are fetched in bounded chunks.
- The Edge CSP/303 hotfix is present in the deployed `auth.py`.