"""Agent task event payloads and idempotent outbox emission."""

from __future__ import annotations

import json
import uuid
from typing import Any

from ..db import Database
from ..events import EventService
from ..timeutil import isoformat, parse_iso, utcnow
from .antigravity import normalize_outcome
from .quota import (
    QUOTA_SCHEMA_VERSION,
    QUOTA_SCOPE,
    normalize_snapshot,
    pair_attribution,
)
from .repository import STATUS_TO_EVENT, AgentRepository


def _unknown_usage() -> dict[str, Any]:
    return {
        "input_tokens": None,
        "output_tokens": None,
        "cache_read_tokens": None,
        "cache_write_tokens": None,
        "reasoning_tokens": None,
        "requests": None,
        "steps": None,
        "cost_usd": None,
    }


def _unknown_resources() -> dict[str, Any]:
    return {
        "cpu_peak_percent": None,
        "ram_peak_bytes": None,
        "disk_bytes": None,
        "active_seconds": None,
    }


class AgentEventPublisher:
    def __init__(self, db: Database, events: EventService, repository: AgentRepository) -> None:
        self.db = db
        self.events = events
        self.repository = repository

    def emit_started(self, task: dict[str, Any]) -> bool:
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM agent_tasks WHERE id=?", (task["id"],)).fetchone()
            if row is None or row["started_event_emitted"] or not row["started_at"]:
                return False
            quota = self._quota_payload(dict(row), self._metrics(dict(row)), terminal=False)
            data = {
                "task_id": row["id"],
                "run_id": row["run_id"],
                "executor": row["executor"],
                "provider": row["provider"],
                "subscription": row["subscription"],
                "model": row["model"],
                "reasoning": row["reasoning"],
                "session_id": row["session_id"],
                "status": "started",
                "started_at": row["started_at"],
                "stop_reason": "running",
                "quota": quota,
                "quota_before": quota["before"],
                "quota_after": None,
            }
            if row["executor"] == "antigravity":
                data["provider_quota"] = self._metrics(dict(row)).get("provider_quota", {"before": None, "after": None})
            self.events.emit_in_transaction(
                conn,
                event_id="evt_" + uuid.uuid4().hex,
                name="task.started",
                data=data,
                occurred_at=row["started_at"],
            )
            conn.execute("UPDATE agent_tasks SET started_event_emitted=1 WHERE id=?", (row["id"],))
        self.events.wake()
        return True

    def emit_terminal(self, task: dict[str, Any]) -> bool:
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM agent_tasks WHERE id=?", (task["id"],)).fetchone()
            if row is None or row["terminal_event_emitted"] or row["status"] not in STATUS_TO_EVENT:
                return False
            payload = self._terminal_payload(dict(row))
            self.events.emit_in_transaction(
                conn,
                event_id="evt_" + uuid.uuid4().hex,
                name=STATUS_TO_EVENT[row["status"]],
                data=payload,
                occurred_at=row["finished_at"] or isoformat(utcnow()),
            )
            conn.execute("UPDATE agent_tasks SET terminal_event_emitted=1 WHERE id=?", (row["id"],))
        self.events.wake()
        return True

    def _terminal_payload(self, row: dict[str, Any]) -> dict[str, Any]:
        metrics = self._metrics(row)
        usage = _unknown_usage()
        usage.update({key: value for key, value in (metrics.get("usage") or {}).items() if key in usage})
        resources = _unknown_resources()
        resources.update(
            {key: value for key, value in (metrics.get("resource_usage") or {}).items() if key in resources}
        )
        started_at = row["started_at"]
        finished_at = row["finished_at"] or isoformat(utcnow())
        duration_ms = metrics.get("duration_ms")
        if duration_ms is None and started_at:
            duration_ms = int((parse_iso(finished_at) - parse_iso(started_at)).total_seconds() * 1000)
        if row["executor"] == "antigravity":
            message = "Antigravity task finished; read the authorized MCP result for details."
        else:
            message = row["result_summary"] or row["error"] or row["stop_reason"] or row["status"]
        quota = self._quota_payload(row, metrics, terminal=True)
        data: dict[str, Any] = {
            "task_id": row["id"],
            "run_id": row["run_id"],
            "executor": row["executor"],
            "provider": row["provider"],
            "subscription": row["subscription"],
            "model": row["model"],
            "reasoning": row["reasoning"],
            "session_id": row["session_id"],
            "status": row["status"],
            "started_at": started_at,
            "finished_at": finished_at,
            "duration_ms": duration_ms,
            "exit_code": row["exit_code"],
            "result_available": bool(row["result_available"]),
            "stop_reason": row["stop_reason"] or row["status"],
            "message": str(message)[:2000],
            "usage": usage,
            "resource_usage": resources,
            "quota": quota,
            "quota_before": quota["before"],
            "quota_after": quota["after"],
        }
        if row["executor"] == "antigravity":
            data["provider_quota"] = metrics.get("provider_quota", {"before": None, "after": None})
            outcome = normalize_outcome(metrics.get("provider_outcome"))
            if outcome is not None:
                data["provider_outcome"] = outcome
        if row["status"] == "completed":
            data["label"] = None
            data["completed_at"] = finished_at
        return data

    @staticmethod
    def _metrics(row: dict[str, Any]) -> dict[str, Any]:
        try:
            value = json.loads(row.get("metrics_json") or "{}")
        except ValueError:
            return {}
        return value if isinstance(value, dict) else {}

    def _quota_payload(
        self,
        row: dict[str, Any],
        metrics: dict[str, Any],
        *,
        terminal: bool,
    ) -> dict[str, Any]:
        provider = row.get("provider")
        subscription = row.get("subscription")
        before = normalize_snapshot(
            metrics.get("quota_before"),
            provider=provider,
            subscription=subscription,
            default_status="not_measured",
        )
        after = None
        if terminal:
            stop_reason = row.get("stop_reason")
            default_status = "timeout" if stop_reason == "timeout" else "unknown"
            if row.get("status") == "interrupted":
                default_status = "interrupted"
            after = normalize_snapshot(
                metrics.get("quota_after"),
                provider=provider,
                subscription=subscription,
                default_status=default_status,
            )
        return {
            "schema_version": QUOTA_SCHEMA_VERSION,
            "scope": QUOTA_SCOPE,
            "source": before["source"],
            "before": before,
            "after": after,
            "attribution": pair_attribution(before, after, local_overlap=self._local_overlap(row)),
        }

    def _local_overlap(self, row: dict[str, Any]) -> bool | None:
        """Report a known local overlap without turning it into attribution."""

        started_at = row.get("started_at")
        if not started_at:
            return None
        finished_at = row.get("finished_at") or isoformat(utcnow())
        count = self.db.scalar(
            "SELECT COUNT(*) FROM agent_tasks "
            "WHERE id<>? AND provider=? AND subscription IS ? AND started_at IS NOT NULL "
            "AND started_at < ? AND (finished_at IS NULL OR finished_at > ?)",
            (
                row.get("id"),
                row.get("provider"),
                row.get("subscription"),
                finished_at,
                started_at,
            ),
        )
        return bool(count)
