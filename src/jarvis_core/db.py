"""SQLite persistence.

One process owns one connection. Writes are serialized with an in-process
lock and a SQLite ``BEGIN IMMEDIATE`` transaction. This is intentional for the
single-instance 0.2 server; horizontal scaling will require a shared
database and a distributed delivery lease.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 6

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    label TEXT,
    status TEXT NOT NULL CHECK (status IN ('scheduled','running','completed','failed','cancelled')),
    created_at TEXT NOT NULL,
    started_at TEXT,
    complete_at TEXT NOT NULL,
    completed_at TEXT,
    result_json TEXT,
    error TEXT,
    event_emitted INTEGER NOT NULL DEFAULT 0 CHECK (event_emitted IN (0,1))
);
CREATE INDEX IF NOT EXISTS ix_tasks_due ON tasks(status, complete_at);
CREATE INDEX IF NOT EXISTS ix_tasks_event_backlog ON tasks(status, event_emitted);

CREATE TABLE IF NOT EXISTS subscriptions (
    id TEXT PRIMARY KEY,
    principal TEXT NOT NULL,
    name TEXT NOT NULL,
    arguments_json TEXT NOT NULL,
    callback_url TEXT NOT NULL,
    secret_encrypted BLOB NOT NULL,
    previous_secret_encrypted BLOB,
    previous_secret_valid_until TEXT,
    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0,1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    expires_at TEXT,
    verified_at TEXT,
    last_delivery_status TEXT,
    UNIQUE (principal, name, callback_url, arguments_json)
);
CREATE INDEX IF NOT EXISTS ix_subscriptions_event ON subscriptions(name, active);
CREATE INDEX IF NOT EXISTS ix_subscriptions_expiry ON subscriptions(active, expires_at);

CREATE TABLE IF NOT EXISTS callback_verifications (
    principal TEXT NOT NULL,
    callback_url TEXT NOT NULL,
    verified_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    PRIMARY KEY (principal, callback_url)
);

CREATE TABLE IF NOT EXISTS callback_challenges (
    id TEXT PRIMARY KEY,
    principal TEXT NOT NULL,
    callback_url TEXT NOT NULL,
    subscription_id TEXT NOT NULL,
    challenge_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_callback_challenges_expiry ON callback_challenges(expires_at);

CREATE TABLE IF NOT EXISTS event_occurrences (
    event_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    data_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_event_occurrences_name ON event_occurrences(name, occurred_at);

CREATE TABLE IF NOT EXISTS webhook_deliveries (
    delivery_id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL REFERENCES event_occurrences(event_id) ON DELETE CASCADE,
    subscription_id TEXT NOT NULL REFERENCES subscriptions(id) ON DELETE CASCADE,
    status TEXT NOT NULL CHECK (status IN ('pending','delivering','delivered','abandoned','cancelled')),
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT NOT NULL,
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    delivered_at TEXT,
    UNIQUE (event_id, subscription_id)
);
CREATE INDEX IF NOT EXISTS ix_deliveries_due ON webhook_deliveries(status, next_attempt_at);
CREATE INDEX IF NOT EXISTS ix_deliveries_subscription ON webhook_deliveries(subscription_id, status);

CREATE TABLE IF NOT EXISTS metrics (
    metric_id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    value REAL NOT NULL,
    labels_json TEXT,
    recorded_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_metrics_name_time ON metrics(name, recorded_at);
"""

AUTH_SCHEMA = """
CREATE TABLE IF NOT EXISTS oauth_clients (
    client_id TEXT PRIMARY KEY,
    client_json_encrypted BLOB NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS oauth_pending_authorizations (
    id TEXT PRIMARY KEY,
    client_id TEXT NOT NULL,
    scopes_json TEXT NOT NULL,
    code_challenge TEXT NOT NULL,
    redirect_uri TEXT NOT NULL,
    redirect_uri_provided_explicitly INTEGER NOT NULL CHECK (redirect_uri_provided_explicitly IN (0,1)),
    resource TEXT,
    state TEXT,
    subject TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_oauth_pending_expiry ON oauth_pending_authorizations(expires_at);

CREATE TABLE IF NOT EXISTS oauth_authorization_codes (
    code_hash TEXT PRIMARY KEY,
    client_id TEXT NOT NULL,
    scopes_json TEXT NOT NULL,
    code_challenge TEXT NOT NULL,
    redirect_uri TEXT NOT NULL,
    redirect_uri_provided_explicitly INTEGER NOT NULL CHECK (redirect_uri_provided_explicitly IN (0,1)),
    resource TEXT,
    subject TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    used_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_oauth_codes_expiry ON oauth_authorization_codes(expires_at);

CREATE TABLE IF NOT EXISTS oauth_access_tokens (
    token_hash TEXT PRIMARY KEY,
    grant_id TEXT NOT NULL,
    client_id TEXT NOT NULL,
    scopes_json TEXT NOT NULL,
    resource TEXT,
    subject TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at REAL NOT NULL,
    revoked_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_oauth_access_grant ON oauth_access_tokens(grant_id);

CREATE TABLE IF NOT EXISTS oauth_refresh_tokens (
    token_hash TEXT PRIMARY KEY,
    grant_id TEXT NOT NULL,
    client_id TEXT NOT NULL,
    scopes_json TEXT NOT NULL,
    resource TEXT,
    subject TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at REAL NOT NULL,
    revoked_at TEXT,
    replaced_by_hash TEXT
);
CREATE INDEX IF NOT EXISTS ix_oauth_refresh_grant ON oauth_refresh_tokens(grant_id);
CREATE INDEX IF NOT EXISTS ix_oauth_refresh_expiry ON oauth_refresh_tokens(expires_at);
"""

AGENT_SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_tasks (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL UNIQUE,
    request_hash TEXT NOT NULL,
    project TEXT NOT NULL,
    project_path TEXT NOT NULL,
    executor TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    reasoning TEXT,
    subscription TEXT,
    prompt TEXT NOT NULL,
    timeout_seconds INTEGER NOT NULL,
    branch TEXT,
    base_ref TEXT,
    base_sha TEXT,
    worktree TEXT,
    workdir TEXT,
    status TEXT NOT NULL CHECK (
        status IN ('queued','starting','running','completed','failed','cancelled','interrupted')
    ),
    created_at TEXT NOT NULL,
    queued_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    pid INTEGER,
    pgid INTEGER,
    session_id TEXT,
    exit_code INTEGER,
    stop_reason TEXT,
    result_available INTEGER NOT NULL DEFAULT 0 CHECK (result_available IN (0,1)),
    result_summary TEXT,
    artifact_dir TEXT,
    stdout_path TEXT,
    stderr_path TEXT,
    session_export_path TEXT,
    heartbeat_at TEXT,
    cancel_requested INTEGER NOT NULL DEFAULT 0 CHECK (cancel_requested IN (0,1)),
    started_event_emitted INTEGER NOT NULL DEFAULT 0 CHECK (started_event_emitted IN (0,1)),
    terminal_event_emitted INTEGER NOT NULL DEFAULT 0 CHECK (terminal_event_emitted IN (0,1)),
    attempts INTEGER NOT NULL DEFAULT 0,
    metrics_json TEXT,
    error TEXT
);
CREATE INDEX IF NOT EXISTS ix_agent_tasks_status ON agent_tasks(status, queued_at);
CREATE INDEX IF NOT EXISTS ix_agent_tasks_heartbeat ON agent_tasks(status, heartbeat_at);

CREATE TABLE IF NOT EXISTS agent_executor_state (
    name TEXT PRIMARY KEY,
    version TEXT,
    available INTEGER NOT NULL DEFAULT 0 CHECK (available IN (0,1)),
    checked_at TEXT,
    details_json TEXT
);
"""

QUOTA_SCHEMA = """
CREATE TABLE IF NOT EXISTS quota_snapshots (
    snapshot_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    subscription TEXT,
    scope TEXT NOT NULL,
    bucket_id TEXT NOT NULL,
    window_id TEXT NOT NULL,
    window_kind TEXT NOT NULL,
    window_minutes INTEGER,
    used_percent REAL,
    remaining_percent REAL,
    raw_percent REAL,
    raw_percent_semantics TEXT NOT NULL DEFAULT 'unknown',
    remaining_absolute REAL,
    unit TEXT,
    limited INTEGER CHECK (limited IS NULL OR limited IN (0,1)),
    resets_at TEXT,
    measured_at TEXT NOT NULL,
    source TEXT NOT NULL,
    status TEXT NOT NULL,
    correlation_id TEXT,
    phase TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (snapshot_id, bucket_id, window_id)
);
CREATE INDEX IF NOT EXISTS ix_quota_lookup
    ON quota_snapshots(provider, scope, bucket_id, window_id, measured_at DESC);
CREATE INDEX IF NOT EXISTS ix_quota_correlation
    ON quota_snapshots(correlation_id, phase, measured_at DESC);

CREATE TABLE IF NOT EXISTS quota_collector_state (
    provider TEXT NOT NULL,
    scope TEXT NOT NULL,
    status TEXT NOT NULL,
    reason TEXT,
    retry_after_until TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (provider, scope)
);
"""


class Database:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._connection: sqlite3.Connection | None = None

    @property
    def connection(self) -> sqlite3.Connection:
        if self._connection is None:
            raise RuntimeError("Database is not open")
        return self._connection

    def open(self) -> None:
        with self._lock:
            if self._connection is not None:
                return
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with suppress(OSError):
                os.chmod(self.path.parent, 0o700)
            connection = sqlite3.connect(
                self.path,
                isolation_level=None,
                check_same_thread=False,
                timeout=10.0,
            )
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA synchronous=NORMAL")
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("PRAGMA busy_timeout=10000")
            self._connection = connection
            self._migrate()
            with suppress(OSError):
                os.chmod(self.path, 0o600)

    def _migrate(self) -> None:
        version = int(self.connection.execute("PRAGMA user_version").fetchone()[0])
        if version == 0:
            self.connection.executescript(SCHEMA)
            self.connection.executescript(AUTH_SCHEMA)
            self.connection.executescript(AGENT_SCHEMA)
            self._apply_quota_schema()
            self.connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        elif version == 1:
            self.connection.executescript(AUTH_SCHEMA)
            self.connection.executescript(AGENT_SCHEMA)
            self._apply_quota_schema()
            self.connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        elif version == 2:
            self.connection.execute("ALTER TABLE oauth_access_tokens ADD COLUMN grant_id TEXT")
            self.connection.execute("ALTER TABLE oauth_refresh_tokens ADD COLUMN grant_id TEXT")
            self.connection.execute("CREATE INDEX IF NOT EXISTS ix_oauth_access_grant ON oauth_access_tokens(grant_id)")
            self.connection.execute(
                "CREATE INDEX IF NOT EXISTS ix_oauth_refresh_grant ON oauth_refresh_tokens(grant_id)"
            )
            self.connection.executescript(AGENT_SCHEMA)
            self._apply_quota_schema()
            self.connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        elif version == 3:
            self.connection.executescript(AGENT_SCHEMA)
            self._apply_quota_schema()
            self.connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        elif version == 4:
            # Serialize first-start migrations and re-read after acquiring the
            # write lock: another server process may have completed a later
            # version while this connection was opening.
            self.connection.execute("BEGIN IMMEDIATE")
            try:
                version = int(self.connection.execute("PRAGMA user_version").fetchone()[0])
                if version == 4:
                    self.connection.execute("ALTER TABLE agent_tasks ADD COLUMN base_ref TEXT")
                    self.connection.execute("ALTER TABLE agent_tasks ADD COLUMN base_sha TEXT")
                    self._apply_quota_schema()
                    self.connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
                elif version != SCHEMA_VERSION:
                    raise RuntimeError(f"Unsupported database schema version {version}; expected {SCHEMA_VERSION}")
                self.connection.commit()
            except BaseException:
                self.connection.rollback()
                raise
        elif version == 5:
            self.connection.execute("BEGIN IMMEDIATE")
            try:
                version = int(self.connection.execute("PRAGMA user_version").fetchone()[0])
                if version == 5:
                    self._apply_quota_schema()
                    self.connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
                elif version != SCHEMA_VERSION:
                    raise RuntimeError(f"Unsupported database schema version {version}; expected {SCHEMA_VERSION}")
                self.connection.commit()
            except BaseException:
                self.connection.rollback()
                raise
        elif version != SCHEMA_VERSION:
            raise RuntimeError(f"Unsupported database schema version {version}; expected {SCHEMA_VERSION}")

    def _apply_quota_schema(self) -> None:
        for statement in QUOTA_SCHEMA.split(";"):
            if statement.strip():
                self.connection.execute(statement)

    def close(self) -> None:
        with self._lock:
            if self._connection is not None:
                self._connection.close()
                self._connection = None

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            connection = self.connection
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
            except BaseException:
                connection.execute("ROLLBACK")
                raise
            else:
                connection.execute("COMMIT")

    def execute(self, sql: str, parameters: Sequence[Any] = ()) -> sqlite3.Cursor:
        with self._lock:
            return self.connection.execute(sql, parameters)

    def executemany(self, sql: str, parameters: Sequence[Sequence[Any]]) -> sqlite3.Cursor:
        with self._lock:
            return self.connection.executemany(sql, parameters)

    def fetchone(self, sql: str, parameters: Sequence[Any] = ()) -> sqlite3.Row | None:
        with self._lock:
            return self.connection.execute(sql, parameters).fetchone()

    def fetchall(self, sql: str, parameters: Sequence[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return list(self.connection.execute(sql, parameters).fetchall())

    def scalar(self, sql: str, parameters: Sequence[Any] = ()) -> Any:
        row = self.fetchone(sql, parameters)
        return None if row is None else row[0]

    def record_metric(self, name: str, value: float = 1.0, labels: Mapping[str, Any] | None = None, *, at: str) -> None:
        self.execute(
            "INSERT INTO metrics(name, value, labels_json, recorded_at) VALUES(?,?,?,?)",
            (name, float(value), json.dumps(labels, sort_keys=True) if labels else None, at),
        )


def row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return None if row is None else dict(row)
