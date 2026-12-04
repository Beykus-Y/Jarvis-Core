"""Agent task event payloads and idempotent outbox emission."""

from __future__ import annotations

import json
import uuid
from typing import Any

from ..db import Database
from ..events import EventService
from ..timeutil import isoformat, parse_iso, utcnow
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
            }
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
        try:
            metrics = json.loads(row["metrics_json"] or "{}")
        except ValueError:
            metrics = {}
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
        message = row["result_summary"] or row["error"] or row["stop_reason"] or row["status"]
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
        }
        if row["status"] == "completed":
            data["label"] = None
            data["completed_at"] = finished_at
        return data
