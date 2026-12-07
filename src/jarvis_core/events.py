"""MCP Events catalog, subscriptions, outbox, and webhook delivery."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import secrets as random_secrets
import sqlite3
import uuid
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

import jsonschema

from .config import Settings
from .db import Database
from .errors import (
    CallbackVerificationError,
    InvalidEventArguments,
    InvalidSubscriptionUrl,
    SubscriptionLimitReached,
    WebhookError,
)
from .maintenance import MaintenanceError, MaintenanceFenced, MaintenanceGate
from .secrets import SecretBox
from .timeutil import canonical_json, iso_in, isoformat, parse_iso, utcnow
from .update_events import (
    UPDATE_EVENT_NAME,
    UpdateDeliveryLedger,
    UpdateOutcomeError,
    stable_update_event_id,
    validate_update_outcome,
)
from .webhooks import WebhookSender, decode_webhook_secret

logger = logging.getLogger(__name__)

PRINCIPAL_LOCAL = "local"


@dataclass(frozen=True)
class EventDefinition:
    name: str
    description: str
    input_schema: dict[str, Any]
    payload_schema: dict[str, Any]
    delivery: tuple[str, ...] = ("webhook",)

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "delivery": list(self.delivery),
            "inputSchema": self.input_schema,
            "payloadSchema": self.payload_schema,
        }


_TASK_FILTER_SCHEMA = {
    "type": "object",
    "properties": {
        "task_id": {
            "type": "string",
            "description": "Optional task identifier. Omit to receive every matching task.",
            "minLength": 1,
            "maxLength": 128,
        }
    },
    "additionalProperties": False,
}

_USAGE_SCHEMA = {
    "type": "object",
    "properties": {
        "input_tokens": {"type": ["integer", "null"]},
        "output_tokens": {"type": ["integer", "null"]},
        "cache_read_tokens": {"type": ["integer", "null"]},
        "cache_write_tokens": {"type": ["integer", "null"]},
        "reasoning_tokens": {"type": ["integer", "null"]},
        "requests": {"type": ["integer", "null"]},
        "steps": {"type": ["integer", "null"]},
        "cost_usd": {"type": ["number", "null"]},
    },
    "additionalProperties": False,
}

_RESOURCE_USAGE_SCHEMA = {
    "type": "object",
    "properties": {
        "cpu_peak_percent": {"type": ["number", "null"]},
        "ram_peak_bytes": {"type": ["integer", "null"]},
        "disk_bytes": {"type": ["integer", "null"]},
        "active_seconds": {"type": ["number", "null"]},
    },
    "additionalProperties": False,
}

_QUOTA_WINDOW_SCHEMA = {
    "type": "object",
    "properties": {
        "status": {"type": "string", "enum": ["observed", "unknown", "not_applicable"]},
        "percent": {"type": ["number", "null"]},
        "percent_semantics": {"type": "string", "enum": ["unknown", "used", "remaining"]},
        "used_percent": {"type": ["number", "null"], "minimum": 0, "maximum": 100},
        "remaining_percent": {"type": ["number", "null"], "minimum": 0, "maximum": 100},
        "measured_at": {"type": ["string", "null"], "format": "date-time"},
        "limited": {"type": ["boolean", "null"]},
        "resets_at": {"type": ["string", "null"], "format": "date-time"},
        "source_window": {"type": "string"},
    },
    "required": ["status", "percent", "percent_semantics", "limited", "resets_at", "source_window"],
    "additionalProperties": False,
}

_QUOTA_ATTRIBUTION_SCHEMA = {
    "type": "object",
    "properties": {
        "scope": {"type": "string", "enum": ["workspace"]},
        "shared": {"type": "boolean"},
        "personal": {"type": "boolean"},
        "status": {"type": "string", "enum": ["not_attributable"]},
        "reasons": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["scope", "shared", "personal", "status", "reasons"],
    "additionalProperties": False,
}

_QUOTA_SNAPSHOT_SCHEMA = {
    "type": "object",
    "properties": {
        "schema_version": {"type": "integer", "enum": [1]},
        "measured_at": {"type": ["string", "null"], "format": "date-time"},
        "status": {
            "type": "string",
            "enum": [
                "observed",
                "unknown",
                "timeout",
                "unavailable",
                "invalid_response",
                "not_measured",
                "interrupted",
                "not_applicable",
            ],
        },
        "source": {"type": "string"},
        "provider": {"type": ["string", "null"]},
        "subscription": {"type": ["string", "null"]},
        "scope": {"type": "string", "enum": ["workspace"]},
        "windows": {
            "type": "object",
            "properties": {
                "rolling_5h": _QUOTA_WINDOW_SCHEMA,
                "weekly": _QUOTA_WINDOW_SCHEMA,
                "monthly": _QUOTA_WINDOW_SCHEMA,
            },
            "required": ["rolling_5h", "weekly", "monthly"],
            "additionalProperties": False,
        },
        "attribution": _QUOTA_ATTRIBUTION_SCHEMA,
    },
    "required": [
        "schema_version",
        "measured_at",
        "status",
        "source",
        "provider",
        "subscription",
        "scope",
        "windows",
        "attribution",
    ],
    "additionalProperties": False,
}

_AGENT_QUOTA_SCHEMA = {
    "type": "object",
    "properties": {
        "schema_version": {"type": "integer", "enum": [1]},
        "scope": {"type": "string", "enum": ["workspace"]},
        "source": {"type": "string"},
        "before": _QUOTA_SNAPSHOT_SCHEMA,
        "after": {"anyOf": [_QUOTA_SNAPSHOT_SCHEMA, {"type": "null"}]},
        "attribution": _QUOTA_ATTRIBUTION_SCHEMA,
    },
    "required": ["schema_version", "scope", "source", "before", "after", "attribution"],
    "additionalProperties": False,
}

_AGENT_PROPERTIES = {
    "task_id": {"type": "string"},
    "run_id": {"type": "string"},
    "executor": {"type": "string"},
    "provider": {"type": "string"},
    "subscription": {"type": ["string", "null"]},
    "model": {"type": "string"},
    "reasoning": {"type": ["string", "null"]},
    "session_id": {"type": ["string", "null"]},
    "status": {"type": "string"},
    "started_at": {"type": ["string", "null"], "format": "date-time"},
    "finished_at": {"type": "string", "format": "date-time"},
    "duration_ms": {"type": ["integer", "null"]},
    "exit_code": {"type": ["integer", "null"]},
    "result_available": {"type": "boolean"},
    "stop_reason": {"type": "string"},
    "message": {"type": "string"},
    "usage": _USAGE_SCHEMA,
    "resource_usage": _RESOURCE_USAGE_SCHEMA,
    "quota": _AGENT_QUOTA_SCHEMA,
    "quota_before": _QUOTA_SNAPSHOT_SCHEMA,
    "quota_after": {"anyOf": [_QUOTA_SNAPSHOT_SCHEMA, {"type": "null"}]},
    "provider_outcome": {
        "type": "object",
        "description": "Bounded worker delivery evidence, not a task-quality verdict.",
        "properties": {
            "worktree": {"enum": ["changes_present", "no_changes", "unknown"]},
            "response_present": {"type": "boolean"},
            "patch": {"enum": ["observed", "none", "unknown"]},
            "diagnostic": {
                "enum": [
                    None,
                    "antigravity_authentication_required",
                    "antigravity_quota_or_rate_limit",
                    "antigravity_workspace_untrusted",
                    "antigravity_permission_denied",
                ],
            },
        },
        "required": ["worktree", "response_present", "diagnostic"],
        "additionalProperties": False,
    },
    "provider_quota": {
        "type": "object",
        "description": "Independent account model-group quota observations; not per-task consumption.",
        "properties": {"before": {"type": ["object", "null"]}, "after": {"type": ["object", "null"]}},
        "required": ["before", "after"],
        "additionalProperties": False,
    },
}


TASK_COMPLETED = EventDefinition(
    name="task.completed",
    description=(
        "A Jarvis task finished successfully. Simulated tasks and real executor tasks share this "
        "event; use task_id to scope a subscription. Large logs and results are retrieved via MCP tools."
    ),
    input_schema=_TASK_FILTER_SCHEMA,
    payload_schema={
        "type": "object",
        "properties": {
            **_AGENT_PROPERTIES,
            "label": {"type": ["string", "null"]},
            "completed_at": {"type": "string", "format": "date-time"},
        },
        "required": ["task_id", "status", "label", "completed_at", "result_available", "message"],
        "additionalProperties": False,
    },
)

TASK_STARTED = EventDefinition(
    name="task.started",
    description="A real executor process started. The payload carries stable task/run/session identifiers.",
    input_schema=_TASK_FILTER_SCHEMA,
    payload_schema={
        "type": "object",
        "properties": _AGENT_PROPERTIES,
        "required": [
            "task_id",
            "run_id",
            "executor",
            "provider",
            "model",
            "status",
            "started_at",
            "stop_reason",
        ],
        "additionalProperties": False,
    },
)

TASK_FAILED = EventDefinition(
    name="task.failed",
    description="A real executor process failed, timed out, or could not be started.",
    input_schema=_TASK_FILTER_SCHEMA,
    payload_schema={
        "type": "object",
        "properties": _AGENT_PROPERTIES,
        "required": [
            "task_id",
            "run_id",
            "executor",
            "provider",
            "model",
            "status",
            "started_at",
            "finished_at",
            "duration_ms",
            "exit_code",
            "result_available",
            "stop_reason",
            "message",
        ],
        "additionalProperties": False,
    },
)

TASK_CANCELLED = EventDefinition(
    name="task.cancelled",
    description="A real executor task was cancelled before or during execution.",
    input_schema=_TASK_FILTER_SCHEMA,
    payload_schema={
        "type": "object",
        "properties": _AGENT_PROPERTIES,
        "required": [
            "task_id",
            "run_id",
            "executor",
            "provider",
            "model",
            "status",
            "started_at",
            "finished_at",
            "duration_ms",
            "exit_code",
            "result_available",
            "stop_reason",
            "message",
        ],
        "additionalProperties": False,
    },
)

TASK_INTERRUPTED = EventDefinition(
    name="task.interrupted",
    description="A task was interrupted by supervisor shutdown, restart, or an unknown process outcome.",
    input_schema=_TASK_FILTER_SCHEMA,
    payload_schema={
        "type": "object",
        "properties": _AGENT_PROPERTIES,
        "required": [
            "task_id",
            "run_id",
            "executor",
            "provider",
            "model",
            "status",
            "started_at",
            "finished_at",
            "duration_ms",
            "exit_code",
            "result_available",
            "stop_reason",
            "message",
        ],
        "additionalProperties": False,
    },
)

UPDATE_TERMINAL = EventDefinition(
    name=UPDATE_EVENT_NAME,
    description=(
        "A locally verified updater outcome. The payload contains only the terminal status, commit, timestamps, "
        "health booleans, and rollback result."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "update_id": {"type": "string", "minLength": 8, "maxLength": 96},
            "status": {"type": "string", "enum": ["succeeded", "rolled_back", "manual_recovery"]},
        },
        "additionalProperties": False,
    },
    payload_schema={
        "type": "object",
        "properties": {
            "update_id": {"type": "string", "minLength": 8, "maxLength": 96},
            "commit": {"type": "string", "pattern": "^[a-f0-9]{40}$"},
            "status": {"type": "string", "enum": ["succeeded", "rolled_back", "manual_recovery"]},
            "timestamps": {
                "type": "object",
                "properties": {
                    "started_at": {"type": "string", "format": "date-time"},
                    "completed_at": {"type": "string", "format": "date-time"},
                },
                "required": ["started_at", "completed_at"],
                "additionalProperties": False,
            },
            "health": {
                "type": "object",
                "properties": {key: {"type": "boolean"} for key in ("database", "api", "mcp", "supervisor", "worker")},
                "required": ["database", "api", "mcp", "supervisor", "worker"],
                "additionalProperties": False,
            },
            "rollback": {"type": "string", "enum": ["not_needed", "completed", "failed", "not_attempted"]},
        },
        "required": ["update_id", "commit", "status", "timestamps", "health", "rollback"],
        "additionalProperties": False,
    },
)

EVENTS: tuple[EventDefinition, ...] = (
    TASK_COMPLETED,
    TASK_STARTED,
    TASK_FAILED,
    TASK_CANCELLED,
    TASK_INTERRUPTED,
    UPDATE_TERMINAL,
)
_EVENTS_BY_NAME = {event.name: event for event in EVENTS}


def event_catalog() -> list[dict[str, Any]]:
    return [event.as_dict() for event in EVENTS]


def get_event_definition(name: str) -> EventDefinition | None:
    return _EVENTS_BY_NAME.get(name)


def validate_event_arguments(name: str, arguments: dict[str, Any]) -> None:
    definition = get_event_definition(name)
    if definition is None:
        raise KeyError(name)
    try:
        jsonschema.Draft202012Validator(definition.input_schema).validate(arguments)
    except jsonschema.ValidationError as exc:
        raise InvalidEventArguments(exc.message) from exc


def arguments_match(subscription_arguments: dict[str, Any], data: dict[str, Any]) -> bool:
    """Subscription filters are an equality subset of the event payload."""

    return all(key in data and data[key] == value for key, value in subscription_arguments.items())


def deterministic_subscription_id(principal: str, callback_url: str, name: str, canonical_arguments: str) -> str:
    material = "\x00".join((principal, callback_url, name, canonical_arguments)).encode("utf-8")
    return "sub_" + hashlib.sha256(material).hexdigest()[:24]


class EventService:
    def __init__(
        self,
        db: Database,
        secret_box: SecretBox,
        sender: WebhookSender,
        settings: Settings,
        *,
        principal: str = PRINCIPAL_LOCAL,
        maintenance: MaintenanceGate | None = None,
        update_delivery_ledger: UpdateDeliveryLedger | None = None,
    ) -> None:
        self.db = db
        self.secret_box = secret_box
        self.sender = sender
        self.settings = settings
        self.principal = principal
        self.maintenance = maintenance
        self.update_delivery_ledger = update_delivery_ledger
        self._wake = asyncio.Event()
        self._worker: asyncio.Task[None] | None = None
        self._stopping = asyncio.Event()
        self._last_iteration_started_at: str | None = None
        self._last_iteration_finished_at: str | None = None
        self._last_iteration_error_at: str | None = None

    # ------------------------------------------------------------------ catalog

    def catalog(self) -> list[dict[str, Any]]:
        return event_catalog()

    def terminal_delivery_report(
        self,
        *,
        task_id: str,
        run_id: str | None = None,
        principal: str | None = None,
    ) -> dict[str, Any]:
        """Return read-only terminal event delivery state for one principal."""

        from .delivery_diagnostics import terminal_delivery_report

        report = terminal_delivery_report(
            self.db,
            task_id=task_id,
            run_id=run_id,
            principal=principal or self.principal,
        )
        if report["deliveries"]:
            worker_state = "not_running"
            if self._worker is not None:
                worker_state = "exited" if self._worker.done() else "running"
            report["dispatcher"] = {
                "scope": "serving_process",
                "state": worker_state,
                "last_iteration_started_at": self._last_iteration_started_at,
                "last_iteration_finished_at": self._last_iteration_finished_at,
                "last_error_at": self._last_iteration_error_at,
                "last_error": "dispatch_iteration_failed" if self._last_iteration_error_at is not None else None,
            }
        return report

    # -------------------------------------------------------------- subscriptions

    async def subscribe(
        self,
        *,
        name: str,
        arguments: dict[str, Any],
        callback_url: str,
        secret: str,
        ttl_ms: int | None,
        principal: str | None = None,
    ) -> dict[str, Any]:
        principal = principal or self.principal
        definition = get_event_definition(name)
        if definition is None:
            raise KeyError(name)
        validate_event_arguments(name, arguments)
        try:
            decode_webhook_secret(secret)
        except ValueError as exc:
            raise InvalidSubscriptionUrl(f"invalid_secret: {exc}") from exc

        if ttl_ms is not None:
            if ttl_ms < 0:
                raise InvalidSubscriptionUrl("ttlMs must be non-negative or null")
            ttl_seconds = ttl_ms / 1000
        else:
            ttl_seconds = None

        canonical_args = canonical_json(arguments)
        subscription_id = deterministic_subscription_id(principal, callback_url, name, canonical_args)

        existing = self.db.fetchone(
            "SELECT * FROM subscriptions WHERE principal=? AND name=? AND callback_url=? AND arguments_json=?",
            (principal, name, callback_url, canonical_args),
        )
        if existing is None:
            active_count = int(
                self.db.scalar(
                    "SELECT COUNT(*) FROM subscriptions WHERE principal=? AND active=1",
                    (principal,),
                )
                or 0
            )
            if active_count >= self.settings.max_subscriptions:
                raise SubscriptionLimitReached(self.settings.max_subscriptions)

        try:
            self.sender.policy.validate(callback_url)
        except WebhookError as exc:
            if exc.reason in {"invalid_url", "https_required", "private_address"}:
                raise InvalidSubscriptionUrl(exc.reason) from exc
            raise CallbackVerificationError(exc.reason) from exc

        now = utcnow()
        if ttl_seconds is None:
            expires_at = None
        else:
            granted = max(
                self.settings.subscription_min_ttl_seconds, min(ttl_seconds, self.settings.subscription_max_ttl_seconds)
            )
            expires_at = iso_in(granted, now=now)

        verified = self._verification_is_cached(principal, callback_url, now=now)
        if not verified:
            await self._verify_callback(principal, callback_url, subscription_id, secret, now=now)

        encrypted = self.secret_box.encrypt(secret)
        previous_encrypted: bytes | None = None
        previous_valid_until: str | None = None
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM subscriptions WHERE principal=? AND name=? AND callback_url=? AND arguments_json=?",
                (principal, name, callback_url, canonical_args),
            ).fetchone()
            if row is not None:
                old_secret = self.secret_box.decrypt(row["secret_encrypted"])
                if old_secret != secret:
                    previous_encrypted = row["secret_encrypted"]
                    previous_valid_until = iso_in(self.settings.webhook_secret_rotation_grace_seconds, now=now)
                else:
                    previous_encrypted = row["previous_secret_encrypted"]
                    previous_valid_until = row["previous_secret_valid_until"]
                conn.execute(
                    """
                    UPDATE subscriptions
                    SET secret_encrypted=?, previous_secret_encrypted=?, previous_secret_valid_until=?,
                        active=1, updated_at=?, expires_at=?, verified_at=?
                    WHERE id=?
                    """,
                    (
                        encrypted,
                        previous_encrypted,
                        previous_valid_until,
                        isoformat(now),
                        expires_at,
                        isoformat(now),
                        row["id"],
                    ),
                )
                subscription_id = row["id"]
            else:
                conn.execute(
                    """
                    INSERT INTO subscriptions(
                        id, principal, name, arguments_json, callback_url, secret_encrypted,
                        previous_secret_encrypted, previous_secret_valid_until, active,
                        created_at, updated_at, expires_at, verified_at
                    ) VALUES(?,?,?,?,?,?,?,?,1,?,?,?,?)
                    """,
                    (
                        subscription_id,
                        principal,
                        name,
                        canonical_args,
                        callback_url,
                        encrypted,
                        None,
                        None,
                        isoformat(now),
                        isoformat(now),
                        expires_at,
                        isoformat(now),
                    ),
                )
            conn.execute(
                "INSERT INTO callback_verifications(principal, callback_url, verified_at, expires_at) "
                "VALUES(?,?,?,?) ON CONFLICT(principal, callback_url) DO UPDATE SET "
                "verified_at=excluded.verified_at, expires_at=excluded.expires_at",
                (
                    principal,
                    callback_url,
                    isoformat(now),
                    iso_in(self.settings.callback_verification_ttl_seconds, now=now),
                ),
            )
            conn.execute(
                "INSERT INTO metrics(name, value, labels_json, recorded_at) VALUES(?,?,?,?)",
                ("events.subscriptions.created", 1, json.dumps({"event": name}), isoformat(now)),
            )
        return {
            "id": subscription_id,
            "refreshBefore": expires_at,
            "cursor": None,
            "truncated": False,
        }

    async def unsubscribe(
        self, *, name: str, arguments: dict[str, Any], callback_url: str, principal: str | None = None
    ) -> dict[str, Any]:
        principal = principal or self.principal
        canonical_args = canonical_json(arguments)
        now = utcnow()
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT id FROM subscriptions WHERE principal=? AND name=? AND callback_url=? AND arguments_json=?",
                (principal, name, callback_url, canonical_args),
            ).fetchone()
            if row is not None:
                conn.execute("UPDATE subscriptions SET active=0, updated_at=? WHERE id=?", (isoformat(now), row["id"]))
                conn.execute(
                    "UPDATE webhook_deliveries SET status='cancelled', updated_at=? "
                    "WHERE subscription_id=? AND status IN ('pending','delivering')",
                    (isoformat(now), row["id"]),
                )
                conn.execute(
                    "INSERT INTO metrics(name, value, labels_json, recorded_at) VALUES(?,?,?,?)",
                    ("events.subscriptions.deleted", 1, None, isoformat(now)),
                )
        return {}

    def _verification_is_cached(self, principal: str, callback_url: str, *, now) -> bool:
        row = self.db.fetchone(
            "SELECT expires_at FROM callback_verifications WHERE principal=? AND callback_url=?",
            (principal, callback_url),
        )
        return row is not None and parse_iso(row["expires_at"]) > now

    async def _verify_callback(
        self, principal: str, callback_url: str, subscription_id: str, secret: str, *, now
    ) -> None:
        challenge = random_secrets.token_urlsafe(32)
        challenge_id = "ch_" + uuid.uuid4().hex
        challenge_hash = hashlib.sha256(challenge.encode("utf-8")).hexdigest()
        self.db.execute(
            "INSERT INTO callback_challenges(id, principal, callback_url, subscription_id, challenge_hash, "
            "created_at, expires_at) VALUES(?,?,?,?,?,?,?)",
            (
                challenge_id,
                principal,
                callback_url,
                subscription_id,
                challenge_hash,
                isoformat(now),
                iso_in(self.settings.callback_challenge_ttl_seconds, now=now),
            ),
        )
        try:
            await asyncio.to_thread(
                self.sender.verify_callback,
                url=callback_url,
                subscription_id=subscription_id,
                secret=secret,
                challenge=challenge,
            )
        except WebhookError as exc:
            raise CallbackVerificationError(exc.reason) from exc
        finally:
            # The challenge is single-use whether verification succeeded or failed.
            self.db.execute("DELETE FROM callback_challenges WHERE id=?", (challenge_id,))
        logger.info("Verified webhook callback for subscription %s", subscription_id)

    # -------------------------------------------------------------------- outbox

    def emit_event(self, name: str, data: dict[str, Any], *, occurred_at: str | None = None) -> str:
        """Persist one event occurrence and enqueue its matching subscriptions."""

        timestamp = occurred_at or isoformat(utcnow())
        event_id = "evt_" + uuid.uuid4().hex
        with self.db.transaction() as conn:
            self.emit_in_transaction(conn, event_id=event_id, name=name, data=data, occurred_at=timestamp)
        self.wake()
        return event_id

    def emit_in_transaction(
        self,
        conn,
        *,
        event_id: str,
        name: str,
        data: dict[str, Any],
        occurred_at: str,
    ) -> None:
        now = isoformat(utcnow())
        conn.execute(
            "INSERT INTO event_occurrences(event_id, name, occurred_at, data_json, created_at) VALUES(?,?,?,?,?)",
            (event_id, name, occurred_at, json.dumps(data, separators=(",", ":"), ensure_ascii=False), now),
        )
        rows = conn.execute(
            "SELECT id, arguments_json FROM subscriptions "
            "WHERE name=? AND active=1 AND (expires_at IS NULL OR expires_at > ?)",
            (name, now),
        ).fetchall()
        queued = 0
        for row in rows:
            arguments = json.loads(row["arguments_json"])
            if not arguments_match(arguments, data):
                continue
            conn.execute(
                "INSERT OR IGNORE INTO webhook_deliveries("
                "event_id, subscription_id, status, attempts, next_attempt_at, created_at, updated_at"
                ") VALUES(?,?,'pending',0,?,?,?)",
                (event_id, row["id"], now, now, now),
            )
            queued += 1
        conn.execute(
            "INSERT INTO metrics(name, value, labels_json, recorded_at) VALUES(?,?,?,?)",
            ("events.emitted", 1, json.dumps({"event": name, "queued": queued}), now),
        )

    def import_update_event(self, *, event_id: str, data: dict[str, Any], occurred_at: str) -> bool:
        """Idempotently persist a validated local update outcome under normal admission."""
        if self.maintenance is None:
            raise UpdateOutcomeError("update event import requires the maintenance admission gate")
        try:
            checked = validate_update_outcome({"schema_version": 1, **data})
            expected_id = stable_update_event_id(checked["update_id"])
            jsonschema.validate(data, UPDATE_TERMINAL.payload_schema)
        except (UpdateOutcomeError, jsonschema.ValidationError) as exc:
            raise UpdateOutcomeError("update event payload is invalid") from exc
        if event_id != expected_id or occurred_at != checked["timestamps"]["completed_at"]:
            raise UpdateOutcomeError("update event identifier or timestamp is inconsistent")
        canonical_data = canonical_json(data)
        with self.maintenance.admission():
            if self.update_delivery_ledger is not None and self.update_delivery_ledger.was_delivered(event_id):
                return False
            with self.db.transaction() as conn:
                existing = conn.execute(
                    "SELECT name, occurred_at, data_json FROM event_occurrences WHERE event_id=?", (event_id,)
                ).fetchone()
                if existing is not None:
                    if (
                        existing["name"] != UPDATE_EVENT_NAME
                        or existing["occurred_at"] != occurred_at
                        or canonical_json(json.loads(existing["data_json"])) != canonical_data
                    ):
                        raise UpdateOutcomeError("update event id conflicts with an existing occurrence")
                    return False
                self.emit_in_transaction(
                    conn,
                    event_id=event_id,
                    name=UPDATE_EVENT_NAME,
                    data=data,
                    occurred_at=occurred_at,
                )
        self.wake()
        return True

    def wake(self) -> None:
        self._wake.set()

    # ------------------------------------------------------------------- worker

    async def start_worker(self) -> None:
        if self._worker is not None:
            return
        now = utcnow()
        stale_before = iso_in(-60, now=now)
        with self.db.transaction() as conn:
            # Another process may be delivering right now. Only reclaim rows
            # whose lease is clearly stale; this prevents duplicate sends when
            # the MCP service and supervisor both start workers.
            conn.execute(
                "UPDATE webhook_deliveries SET status='pending', updated_at=?, last_error='recovered_after_restart' "
                "WHERE status='delivering' AND updated_at <= ?",
                (isoformat(now), stale_before),
            )
            conn.execute(
                "UPDATE subscriptions SET active=0, updated_at=? WHERE active=1 AND expires_at IS NOT NULL AND expires_at <= ?",
                (isoformat(now), isoformat(now)),
            )
            conn.execute(
                "UPDATE webhook_deliveries SET status='cancelled', updated_at=? "
                "WHERE status IN ('pending','delivering') AND subscription_id IN "
                "(SELECT id FROM subscriptions WHERE active=0)",
                (isoformat(now),),
            )
        self._stopping.clear()
        self._last_iteration_started_at = None
        self._last_iteration_finished_at = None
        self._last_iteration_error_at = None
        self._worker = asyncio.create_task(self._worker_loop(), name="jarvis-event-delivery")

    async def stop_worker(self) -> None:
        self._stopping.set()
        self._wake.set()
        worker = self._worker
        self._worker = None
        if worker is not None:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    async def _worker_loop(self) -> None:
        while not self._stopping.is_set():
            self._last_iteration_started_at = isoformat(utcnow())
            try:
                processed = await self.dispatch_once()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - transient outbox/database failures must not kill delivery
                self._last_iteration_error_at = isoformat(utcnow())
                logger.exception("Event delivery iteration failed; the worker will retry")
                processed = False
            self._last_iteration_finished_at = isoformat(utcnow())
            if processed:
                continue
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout=self.settings.event_worker_poll_seconds)
            self._wake.clear()

    async def dispatch_once(self) -> bool:
        activity = None
        if self.maintenance is not None:
            try:
                activity = await self._acquire_background_activity()
            except (MaintenanceError, MaintenanceFenced):
                return False
        try:
            delivery = self._claim_next_delivery()
            if delivery is None:
                return False
            await self._deliver(delivery)
            return True
        finally:
            if activity is not None:
                await asyncio.to_thread(self.maintenance.finish_worker_activity, activity)

    async def _acquire_background_activity(self) -> str:
        """Acquire a lease without losing its token to cancellation of to_thread."""
        assert self.maintenance is not None
        acquire = asyncio.create_task(asyncio.to_thread(self.maintenance.start_background_activity, "event_delivery"))
        try:
            return await asyncio.shield(acquire)
        except asyncio.CancelledError as cancellation:
            # Cancellation cannot stop the synchronous SQLite call in its thread.
            # Wait for its outcome and, if it inserted a lease, release only that
            # token before allowing cancellation to escape the delivery worker.
            try:
                activity = await asyncio.shield(acquire)
            except BaseException as acquire_error:
                raise cancellation from acquire_error
            release = asyncio.create_task(asyncio.to_thread(self.maintenance.finish_worker_activity, activity))
            try:
                await asyncio.shield(release)
            except BaseException as release_error:
                logger.error("Could not release event-delivery activity after cancellation", exc_info=True)
                raise cancellation from release_error
            raise cancellation

    def _claim_next_delivery(self) -> dict[str, Any] | None:
        now = isoformat(utcnow())
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT d.*, e.name, e.occurred_at, e.data_json, e.event_id AS event_identifier "
                "FROM webhook_deliveries d JOIN event_occurrences e ON e.event_id=d.event_id "
                "WHERE d.status='pending' AND d.next_attempt_at <= ? "
                "ORDER BY d.next_attempt_at, d.delivery_id LIMIT 1",
                (now,),
            ).fetchone()
            if row is None:
                return None
            updated = conn.execute(
                "UPDATE webhook_deliveries SET status='delivering', attempts=attempts+1, updated_at=? "
                "WHERE delivery_id=? AND status='pending'",
                (now, row["delivery_id"]),
            )
            if updated.rowcount != 1:
                return None
            result = dict(row)
            result["attempts"] = int(row["attempts"]) + 1
            return result

    async def _deliver(self, delivery: dict[str, Any]) -> None:
        now = utcnow()
        subscription = self.db.fetchone("SELECT * FROM subscriptions WHERE id=?", (delivery["subscription_id"],))
        if subscription is None or not subscription["active"]:
            self._finish_delivery(delivery["delivery_id"], "cancelled", now, "subscription_inactive")
            return
        if subscription["expires_at"] is not None and parse_iso(subscription["expires_at"]) <= now:
            self._finish_delivery(delivery["delivery_id"], "cancelled", now, "subscription_expired")
            return

        if delivery["name"] == UPDATE_EVENT_NAME and self.update_delivery_ledger is not None:
            try:
                already_delivered = await asyncio.to_thread(
                    self.update_delivery_ledger.was_delivered, delivery["event_identifier"]
                )
            except UpdateOutcomeError:
                self._retry_delivery(delivery, now, "update_delivery_journal_unavailable")
                return
            if already_delivered:
                self._finish_delivery(delivery["delivery_id"], "delivered", now, "deduplicated_after_restore")
                return

        event = {
            "eventId": delivery["event_identifier"],
            "name": delivery["name"],
            "timestamp": delivery["occurred_at"],
            "data": json.loads(delivery["data_json"]),
            "cursor": None,
        }
        secrets_to_use = [self.secret_box.decrypt(subscription["secret_encrypted"])]
        if (
            subscription["previous_secret_encrypted"]
            and subscription["previous_secret_valid_until"]
            and parse_iso(subscription["previous_secret_valid_until"]) > now
        ):
            secrets_to_use.append(self.secret_box.decrypt(subscription["previous_secret_encrypted"]))

        try:
            outcome = await asyncio.to_thread(
                self.sender.send_event,
                url=subscription["callback_url"],
                subscription_id=subscription["id"],
                secrets=secrets_to_use,
                event=event,
            )
        except WebhookError as exc:
            if exc.permanent:
                self._abandon_delivery(delivery, now, exc.reason)
                if exc.reason in {"private_address", "invalid_url", "https_required"}:
                    self.db.execute(
                        "UPDATE subscriptions SET active=0, updated_at=? WHERE id=?",
                        (isoformat(now), subscription["id"]),
                    )
                return
            self._retry_delivery(delivery, now, exc.reason)
            return
        except Exception:  # noqa: BLE001 - a delivery failure must never kill the worker
            logger.exception("Unexpected webhook delivery failure")
            self._retry_delivery(delivery, now, "unexpected_error")
            return

        if outcome.accepted:
            if delivery["name"] == UPDATE_EVENT_NAME and self.update_delivery_ledger is not None:
                try:
                    await asyncio.to_thread(self.update_delivery_ledger.mark_delivered, delivery["event_identifier"])
                except (OSError, sqlite3.Error, UpdateOutcomeError):
                    logger.warning("Could not persist update event delivery dedupe state")
            self._finish_delivery(delivery["delivery_id"], "delivered", now, None)
            self.db.execute(
                "UPDATE subscriptions SET last_delivery_status=? WHERE id=?",
                (f"delivered:{outcome.status}", subscription["id"]),
            )
            return

        if outcome.status in {410, 413} or 300 <= outcome.status < 400:
            self._finish_delivery(delivery["delivery_id"], "abandoned", now, f"http_{outcome.status}")
            return
        if outcome.status == 429 or 500 <= outcome.status < 600 or outcome.status in {408, 425}:
            self._retry_delivery(delivery, now, f"http_{outcome.status}")
            return
        self._finish_delivery(delivery["delivery_id"], "abandoned", now, f"http_{outcome.status}")

    def _finish_delivery(self, delivery_id: int, status: str, now, error: str | None) -> None:
        self.db.execute(
            "UPDATE webhook_deliveries SET status=?, updated_at=?, delivered_at=?, last_error=? WHERE delivery_id=?",
            (
                status,
                isoformat(now),
                isoformat(now) if status == "delivered" else None,
                error,
                delivery_id,
            ),
        )
        self.db.record_metric(f"events.deliveries.{status}", at=isoformat(now))

    def _abandon_delivery(self, delivery: dict[str, Any], now, reason: str) -> None:
        self._finish_delivery(delivery["delivery_id"], "abandoned", now, reason)

    def _retry_delivery(self, delivery: dict[str, Any], now, reason: str) -> None:
        attempts = int(delivery["attempts"])
        if attempts >= self.settings.webhook_max_attempts:
            self._finish_delivery(delivery["delivery_id"], "abandoned", now, f"retries_exhausted:{reason}")
            return
        delay = min(
            self.settings.webhook_retry_base_seconds * (2 ** max(0, attempts - 1)),
            self.settings.webhook_retry_max_seconds,
        )
        next_attempt = iso_in(delay, now=now)
        self.db.execute(
            "UPDATE webhook_deliveries SET status='pending', updated_at=?, next_attempt_at=?, last_error=? "
            "WHERE delivery_id=?",
            (isoformat(now), next_attempt, reason, delivery["delivery_id"]),
        )
        self.db.record_metric("events.deliveries.retried", at=isoformat(now))
        self._wake.set()
