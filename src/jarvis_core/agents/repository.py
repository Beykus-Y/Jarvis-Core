"""Persistent agent task queue shared by the MCP server and the supervisor."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from ..db import Database
from ..errors import AgentTaskConflict, AgentTaskNotFound
from ..timeutil import isoformat, parse_iso, utcnow
from .worker_reservation import VerifiedReservation

ACTIVE_STATUSES = ("queued", "starting", "running")
TERMINAL_STATUSES = ("completed", "failed", "cancelled", "interrupted")
STATUS_TO_EVENT = {
    "completed": "task.completed",
    "failed": "task.failed",
    "cancelled": "task.cancelled",
    "interrupted": "task.interrupted",
}


def row_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return None if row is None else dict(row)


class AgentRepository:
    def __init__(self, db: Database) -> None:
        self.db = db

    def create(
        self,
        *,
        task_id: str,
        run_id: str,
        request_hash: str,
        project: str,
        project_path: str,
        executor: str,
        provider: str,
        model: str,
        reasoning: str | None,
        subscription: str | None,
        prompt: str,
        timeout_seconds: int,
        branch: str | None,
        worktree: str | None,
        base_ref: str | None = None,
        base_sha: str | None = None,
        expected_result: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Insert a queued task. Return ``(row, created)``; an identical retry is idempotent."""

        now = isoformat(utcnow())
        with self.db.transaction() as conn:
            existing = conn.execute("SELECT * FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
            if existing is not None:
                if existing["request_hash"] != request_hash:
                    raise AgentTaskConflict(f"Task ID already exists with different input: {task_id}")
                return dict(existing), False
            conn.execute(
                """
                INSERT INTO agent_tasks(
                    id, run_id, request_hash, project, project_path, executor, provider,
                    model, reasoning, subscription, prompt, timeout_seconds, branch, worktree,
                    base_ref, base_sha, metrics_json,
                    status, created_at, queued_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'queued',?,?)
                """,
                (
                    task_id,
                    run_id,
                    request_hash,
                    project,
                    project_path,
                    executor,
                    provider,
                    model,
                    reasoning,
                    subscription,
                    prompt,
                    timeout_seconds,
                    branch,
                    worktree,
                    base_ref,
                    base_sha,
                    json.dumps({"expected_result": expected_result}) if expected_result is not None else None,
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
            return dict(row), True

    def get(self, task_id: str) -> dict[str, Any]:
        row = self.db.fetchone("SELECT * FROM agent_tasks WHERE id=?", (task_id,))
        if row is None:
            raise AgentTaskNotFound(task_id)
        return dict(row)

    def get_if_exists(self, task_id: str) -> dict[str, Any] | None:
        row = self.db.fetchone("SELECT * FROM agent_tasks WHERE id=?", (task_id,))
        return row_dict(row)

    def list_active(self) -> list[dict[str, Any]]:
        rows = self.db.fetchall(
            "SELECT * FROM agent_tasks WHERE status IN ('queued','starting','running') ORDER BY created_at, id"
        )
        return [dict(row) for row in rows]

    def claim_next(self) -> dict[str, Any] | None:
        now = isoformat(utcnow())
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM agent_tasks WHERE status='queued' ORDER BY queued_at, id LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            changed = conn.execute(
                "UPDATE agent_tasks SET status='starting', heartbeat_at=?, attempts=attempts+1 "
                "WHERE id=? AND status='queued'",
                (now, row["id"]),
            )
            if changed.rowcount != 1:
                return None
            return dict(conn.execute("SELECT * FROM agent_tasks WHERE id=?", (row["id"],)).fetchone())

    def claim_reserved(self, reservation: VerifiedReservation) -> dict[str, Any] | None:
        """Claim only the exact unexpired run for which an isolated worker confirmed capacity."""

        with self.db.transaction() as conn:
            current = utcnow()
            if parse_iso(reservation.expires_at) <= current:
                return None
            now = isoformat(current)
            changed = conn.execute(
                "UPDATE agent_tasks SET status='starting', heartbeat_at=?, attempts=attempts+1 "
                "WHERE id=? AND run_id=? AND status='queued' AND cancel_requested=0",
                (now, reservation.task_id, reservation.run_id),
            )
            if changed.rowcount != 1:
                return None
            return dict(
                conn.execute(
                    "SELECT * FROM agent_tasks WHERE id=? AND run_id=?",
                    (reservation.task_id, reservation.run_id),
                ).fetchone()
            )

    def defer_reserved_start(self, task_id: str, run_id: str) -> bool:
        """Return a not-yet-started reserved claim to the queue without spending an attempt."""

        with self.db.transaction() as conn:
            changed = conn.execute(
                "UPDATE agent_tasks SET status='queued', attempts=MAX(0, attempts-1), heartbeat_at=NULL, "
                "artifact_dir=NULL, stdout_path=NULL, stderr_path=NULL "
                "WHERE id=? AND run_id=? AND status='starting' AND cancel_requested=0 "
                "AND started_at IS NULL AND started_event_emitted=0",
                (task_id, run_id),
            )
            return changed.rowcount == 1

    def next_queued_id(self) -> str | None:
        row = self.db.fetchone("SELECT id FROM agent_tasks WHERE status='queued' ORDER BY queued_at,id LIMIT 1")
        return str(row["id"]) if row is not None else None

    def mark_running(
        self,
        task_id: str,
        *,
        workdir: str,
        session_id: str | None,
        pid: int,
        pgid: int,
        started_at: str,
    ) -> dict[str, Any]:
        now = isoformat(utcnow())
        self.db.execute(
            "UPDATE agent_tasks SET status='running', workdir=?, session_id=?, pid=?, pgid=?, "
            "started_at=COALESCE(started_at, ?), heartbeat_at=? WHERE id=?",
            (workdir, session_id, pid, pgid, started_at, now, task_id),
        )
        return self.get(task_id)

    def set_session_id(self, task_id: str, session_id: str) -> None:
        self.db.execute(
            "UPDATE agent_tasks SET session_id=? WHERE id=? AND (session_id IS NULL OR session_id='')",
            (session_id, task_id),
        )

    def set_git_context(
        self, task_id: str, *, branch: str, base_sha: str, base_ref: str = "HEAD", workdir: str | None = None
    ) -> None:
        self.db.execute(
            "UPDATE agent_tasks SET branch=?, base_sha=?, base_ref=COALESCE(base_ref, ?), "
            "workdir=COALESCE(?, workdir) WHERE id=? AND status='starting'",
            (branch, base_sha, base_ref, workdir, task_id),
        )

    def archive_worktree(self, task_id: str, run_id: str, old: str, new: str) -> None:
        """Keep terminal worktree lineage pointing at the preserved checkout."""
        with self.db.transaction() as conn:
            updated = conn.execute(
                "UPDATE agent_tasks SET workdir=? WHERE id=? AND run_id=? AND workdir=? "
                "AND executor='antigravity' AND status IN ('completed','failed','cancelled','interrupted')",
                (new, task_id, run_id, old),
            )
            if updated.rowcount != 1:
                raise ValueError("Antigravity worktree archive no longer matches the terminal task")

    def heartbeat(self, task_id: str, *, at: str | None = None) -> None:
        self.db.execute(
            "UPDATE agent_tasks SET heartbeat_at=? WHERE id=? AND status IN ('starting','running')",
            (at or isoformat(utcnow()), task_id),
        )

    def update_metrics(self, task_id: str, metrics: dict[str, Any]) -> None:
        self.db.execute(
            "UPDATE agent_tasks SET metrics_json=? WHERE id=? AND status IN ('starting','running')",
            (json.dumps(metrics, ensure_ascii=False), task_id),
        )

    def record_quota_before(
        self, task_id: str, snapshot: dict[str, Any], provider_quota: dict[str, Any] | None = None
    ) -> None:
        """Persist the pre-start quota snapshot independently of terminal metrics.

        Recovery and a replay of ``task.started`` need the same before snapshot
        even when no final status is ever written by the worker.
        """

        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
            if row is None or row["status"] not in ACTIVE_STATUSES:
                return
            try:
                metrics = json.loads(row["metrics_json"] or "{}")
            except ValueError:
                metrics = {}
            metrics["quota_before"] = snapshot
            if provider_quota is not None:
                metrics["provider_quota"] = provider_quota
            conn.execute(
                "UPDATE agent_tasks SET metrics_json=? WHERE id=?",
                (json.dumps(metrics, ensure_ascii=False), task_id),
            )

    def request_cancel(self, task_id: str) -> dict[str, Any]:
        now = isoformat(utcnow())
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
            if row is None:
                raise AgentTaskNotFound(task_id)
            if row["status"] in TERMINAL_STATUSES:
                return dict(row)
            if row["status"] == "queued":
                conn.execute(
                    "UPDATE agent_tasks SET status='cancelled', cancel_requested=1, finished_at=?, "
                    "stop_reason='cancelled', result_available=0, error='cancelled before start' WHERE id=?",
                    (now, task_id),
                )
            else:
                conn.execute(
                    "UPDATE agent_tasks SET cancel_requested=1 WHERE id=?",
                    (task_id,),
                )
            return dict(conn.execute("SELECT * FROM agent_tasks WHERE id=?", (task_id,)).fetchone())

    def finish(
        self,
        task_id: str,
        *,
        status: str,
        finished_at: str,
        exit_code: int | None,
        started_at: str | None = None,
        stop_reason: str,
        result_available: bool,
        result_summary: str | None,
        metrics: dict[str, Any],
        artifact_dir: str | None = None,
        stdout_path: str | None = None,
        stderr_path: str | None = None,
        session_export_path: str | None = None,
        error: str | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        with self.db.transaction() as conn:
            existing = conn.execute("SELECT * FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
            if existing is None:
                raise AgentTaskNotFound(task_id)
            if existing["status"] in TERMINAL_STATUSES:
                # Terminal state is immutable; a late cleanup must not overwrite it.
                return dict(existing)
            # Keep the caller's acceptance contract across terminalization.
            try:
                metadata = json.loads(existing["metrics_json"] or "{}")
            except (TypeError, ValueError):
                metadata = {}
            if isinstance(metadata, dict) and "expected_result" in metadata:
                metrics = {**metrics, "expected_result": metadata["expected_result"]}
            conn.execute(
                """
                UPDATE agent_tasks SET
                    status=?, started_at=COALESCE(started_at, ?), finished_at=?, exit_code=?,
                    stop_reason=?, result_available=?,
                    result_summary=?, metrics_json=?, artifact_dir=COALESCE(?, artifact_dir),
                    stdout_path=COALESCE(?, stdout_path), stderr_path=COALESCE(?, stderr_path),
                    session_export_path=COALESCE(?, session_export_path), error=?,
                    session_id=COALESCE(?, session_id), heartbeat_at=?
                WHERE id=?
                """,
                (
                    status,
                    started_at,
                    finished_at,
                    exit_code,
                    stop_reason,
                    1 if result_available else 0,
                    result_summary,
                    json.dumps(metrics, ensure_ascii=False),
                    artifact_dir,
                    stdout_path,
                    stderr_path,
                    session_export_path,
                    error,
                    session_id,
                    finished_at,
                    task_id,
                ),
            )
            row = conn.execute("SELECT * FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
            if row is None:
                raise AgentTaskNotFound(task_id)
            return dict(row)

    def mark_started_event(self, task_id: str) -> None:
        self.db.execute("UPDATE agent_tasks SET started_event_emitted=1 WHERE id=?", (task_id,))

    def mark_terminal_event(self, task_id: str) -> None:
        self.db.execute("UPDATE agent_tasks SET terminal_event_emitted=1 WHERE id=?", (task_id,))

    def list_unfinished(self) -> list[dict[str, Any]]:
        rows = self.db.fetchall(
            "SELECT * FROM agent_tasks WHERE status IN ('starting','running') ORDER BY queued_at, id"
        )
        return [dict(row) for row in rows]

    def list_started_event_backlog(self) -> list[dict[str, Any]]:
        rows = self.db.fetchall(
            "SELECT * FROM agent_tasks WHERE started_at IS NOT NULL AND started_event_emitted=0 "
            "ORDER BY started_at LIMIT 1000"
        )
        return [dict(row) for row in rows]

    def list_terminal_event_backlog(self) -> list[dict[str, Any]]:
        rows = self.db.fetchall(
            "SELECT * FROM agent_tasks WHERE status IN ('completed','failed','cancelled','interrupted') "
            "AND terminal_event_emitted=0 ORDER BY finished_at LIMIT 1000"
        )
        return [dict(row) for row in rows]

    def update_paths(
        self,
        task_id: str,
        *,
        artifact_dir: str,
        stdout_path: str,
        stderr_path: str,
        workdir: str | None = None,
    ) -> None:
        self.db.execute(
            "UPDATE agent_tasks SET artifact_dir=?, stdout_path=?, stderr_path=?, "
            "workdir=COALESCE(?, workdir) WHERE id=?",
            (artifact_dir, stdout_path, stderr_path, workdir, task_id),
        )

    def set_executor_state(
        self,
        *,
        name: str,
        version: str | None,
        available: bool,
        details: dict[str, Any],
    ) -> None:
        self.db.execute(
            "INSERT INTO agent_executor_state(name, version, available, checked_at, details_json) "
            "VALUES(?,?,?,?,?) ON CONFLICT(name) DO UPDATE SET "
            "version=excluded.version, available=excluded.available, checked_at=excluded.checked_at, "
            "details_json=excluded.details_json",
            (
                name,
                version,
                1 if available else 0,
                isoformat(utcnow()),
                json.dumps(details, ensure_ascii=False),
            ),
        )

    def get_executor_states(self) -> dict[str, dict[str, Any]]:
        rows = self.db.fetchall("SELECT * FROM agent_executor_state ORDER BY name")
        result: dict[str, dict[str, Any]] = {}
        for row in rows:
            payload = dict(row)
            try:
                payload["details"] = json.loads(payload.pop("details_json") or "{}")
            except ValueError:
                payload["details"] = {}
            result[row["name"]] = payload
        return result

    def terminal_event_names(self) -> dict[str, str]:
        return dict(STATUS_TO_EVENT)
