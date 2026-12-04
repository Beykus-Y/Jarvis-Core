"""Read-only diagnostics for terminal task event delivery.

The report is intentionally narrow: it exposes one terminal event and only the
delivery rows belonging to the requesting principal. Callback URLs, signing
secrets, event payloads, and server-side paths are never returned.
"""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any

from .db import Database

TERMINAL_EVENT_NAMES = (
    "task.completed",
    "task.failed",
    "task.cancelled",
    "task.interrupted",
)

# Restart and delivery workers already produce these bounded reasons. Anything
# else is collapsed so an old or unexpected value cannot leak a URL, token, or
# server path through diagnostics.
_SAFE_REASONS = frozenset(
    {
        "challenge_failed",
        "connection_error",
        "connection_refused",
        "connection_reset",
        "delivery_failed",
        "dns_error",
        "http_4xx",
        "http_5xx",
        "https_required",
        "invalid_event",
        "invalid_url",
        "payload_too_large",
        "private_address",
        "recovered_after_restart",
        "response_too_large",
        "subscription_cancelled",
        "subscription_expired",
        "subscription_inactive",
        "timeout",
        "tls_error",
        "unexpected_error",
    }
)
_HTTP_STATUS_RE = re.compile(r"http_[1-5]\d\d")
_RETRIES_EXHAUSTED_PREFIX = "retries_exhausted:"
_IDENTIFIER_MAX_LENGTH = 128


def _clean_identifier(value: Any, field: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string")
    value = value.strip()
    if not value or len(value) > _IDENTIFIER_MAX_LENGTH:
        raise ValueError(f"{field} must be 1-{_IDENTIFIER_MAX_LENGTH} characters")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise ValueError(f"{field} must not contain control characters")
    return value


def _safe_reason(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        return "delivery_failed"
    reason = value.strip()
    if reason in _SAFE_REASONS or _HTTP_STATUS_RE.fullmatch(reason):
        return reason
    if reason.startswith(_RETRIES_EXHAUSTED_PREFIX):
        inner = reason[len(_RETRIES_EXHAUSTED_PREFIX) :]
        if inner in _SAFE_REASONS or _HTTP_STATUS_RE.fullmatch(inner):
            return reason
    return "delivery_failed"


def _delivery_status(database_status: str) -> str:
    if database_status == "delivered":
        return "sent"
    if database_status in {"pending", "delivering"}:
        return "pending"
    return "abandoned"


def _overall_status(deliveries: list[dict[str, Any]]) -> str:
    if not deliveries:
        return "not-subscribed"
    statuses = {delivery["status"] for delivery in deliveries}
    if "abandoned" in statuses:
        return "abandoned"
    if "pending" in statuses:
        return "pending"
    return "sent"


def _find_terminal_event(db: Database, task_id: str, run_id: str | None) -> dict[str, Any] | None:
    placeholders = ",".join("?" for _ in TERMINAL_EVENT_NAMES)
    sql = (
        "SELECT event_id, name, occurred_at, json_extract(data_json, '$.run_id') AS run_id "
        "FROM event_occurrences "
        f"WHERE name IN ({placeholders}) AND json_extract(data_json, '$.task_id') = ?"
    )
    parameters: list[Any] = [*TERMINAL_EVENT_NAMES, task_id]
    if run_id is not None:
        sql += " AND json_extract(data_json, '$.run_id') = ?"
        parameters.append(run_id)
    sql += " ORDER BY occurred_at DESC, event_id DESC LIMIT 1"
    try:
        row = db.fetchone(sql, parameters)
        return dict(row) if row is not None else None
    except sqlite3.OperationalError:
        # SQLite builds without JSON1 still get a correct, if less efficient,
        # result by parsing the bounded event catalog in Python.
        rows = db.fetchall(
            "SELECT event_id, name, occurred_at, data_json FROM event_occurrences "
            f"WHERE name IN ({placeholders}) ORDER BY occurred_at DESC, event_id DESC",
            TERMINAL_EVENT_NAMES,
        )
        for candidate in rows:
            try:
                data = json.loads(candidate["data_json"])
            except (TypeError, ValueError):
                continue
            if not isinstance(data, dict) or data.get("task_id") != task_id:
                continue
            if run_id is not None and data.get("run_id") != run_id:
                continue
            return {
                "event_id": candidate["event_id"],
                "name": candidate["name"],
                "occurred_at": candidate["occurred_at"],
                "run_id": data.get("run_id"),
            }
        return None


def _own_deliveries(db: Database, event_id: str, principal: str) -> list[dict[str, Any]]:
    rows = db.fetchall(
        "SELECT d.delivery_id, d.status, d.attempts, d.next_attempt_at, d.last_error, "
        "d.updated_at, d.delivered_at, s.id AS subscription_id "
        "FROM webhook_deliveries d JOIN subscriptions s ON s.id=d.subscription_id "
        "WHERE d.event_id=? AND s.principal=? ORDER BY d.delivery_id",
        (event_id, principal),
    )
    deliveries: list[dict[str, Any]] = []
    for row in rows:
        status = _delivery_status(row["status"])
        attempts = int(row["attempts"])
        reason = _safe_reason(row["last_error"])
        if status == "abandoned" and reason is None and row["status"] == "cancelled":
            reason = "subscription_cancelled"
        deliveries.append(
            {
                "subscription_id": row["subscription_id"],
                "status": status,
                "attempts": attempts,
                "last_attempt_at": row["updated_at"] if attempts > 0 else None,
                "next_attempt_at": row["next_attempt_at"] if status == "pending" else None,
                "delivered_at": row["delivered_at"] if status == "sent" else None,
                "reason": reason,
            }
        )
    return deliveries


def terminal_delivery_report(
    db: Database,
    *,
    task_id: str,
    principal: str,
    run_id: str | None = None,
) -> dict[str, Any]:
    """Return a compact, principal-scoped terminal event delivery report."""

    clean_task_id = _clean_identifier(task_id, "task_id")
    clean_run_id = _clean_identifier(run_id, "run_id") if run_id is not None else None
    if not isinstance(principal, str) or not principal:
        raise ValueError("principal is unavailable")

    event = _find_terminal_event(db, clean_task_id, clean_run_id)
    if event is None:
        return {
            "task_id": clean_task_id,
            "run_id": clean_run_id,
            "event": None,
            "status": "not-subscribed",
            "deliveries": [],
        }

    deliveries = _own_deliveries(db, event["event_id"], principal)
    return {
        "task_id": clean_task_id,
        "run_id": clean_run_id if clean_run_id is not None else event.get("run_id"),
        "event": event,
        "status": _overall_status(deliveries),
        "deliveries": deliveries,
    }
