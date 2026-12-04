"""Strict reader and dedupe state for local updater terminal outcomes.

The only source is ``/var/lib/jarvis-core-updater/update-outbox``. That fixed
directory is outside the application SQLite database snapshot. The runtime
never creates it and never accepts an MCP supplied path.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

UPDATE_EVENT_NAME = "update.terminal"
UPDATE_OUTBOX_ROOT = Path("/var/lib/jarvis-core-updater/update-outbox")
UPDATE_DELIVERY_LEDGER_NAME = "update-event-deliveries.sqlite3"
MAX_OUTCOME_BYTES = 8 * 1024
MAX_OUTCOMES = 256
UPDATE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{7,95}$")
COMMIT_RE = re.compile(r"^[a-f0-9]{40}$")
HEALTH_FIELDS = frozenset({"database", "api", "mcp", "supervisor", "worker"})
ROOT_FIELDS = frozenset({"schema_version", "update_id", "commit", "status", "timestamps", "health", "rollback"})
TIMESTAMP_FIELDS = frozenset({"started_at", "completed_at"})
TERMINAL_STATUS = frozenset({"succeeded", "rolled_back", "manual_recovery"})
ROLLBACK_STATUS = frozenset({"not_needed", "completed", "failed", "not_attempted"})


class UpdateOutcomeError(ValueError):
    """A local update outcome is untrusted or malformed."""


def stable_update_event_id(update_id: str) -> str:
    if not isinstance(update_id, str) or not UPDATE_ID_RE.fullmatch(update_id):
        raise UpdateOutcomeError("update outcome id is invalid")
    digest = hashlib.sha256(b"jarvis-core-update-terminal\0" + update_id.encode("ascii")).hexdigest()
    return f"upd_{digest}"


def _exact_fields(value: Any, expected: frozenset[str], label: str) -> None:
    if not isinstance(value, dict) or set(value) != expected:
        raise UpdateOutcomeError(f"update outcome {label} fields are invalid")


def _timestamp(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.endswith("Z") or len(value) > 32:
        raise UpdateOutcomeError(f"update outcome {label} is invalid")
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as exc:
        raise UpdateOutcomeError(f"update outcome {label} is invalid") from exc
    canonical = parsed.isoformat(timespec="microseconds").replace("+00:00", "Z")
    if parsed.tzinfo != timezone.utc or canonical != value:
        raise UpdateOutcomeError(f"update outcome {label} is not canonical UTC")
    return value


def validate_update_outcome(value: Any) -> dict[str, Any]:
    """Copy only the v1, privacy-limited updater outcome fields."""
    _exact_fields(value, ROOT_FIELDS, "root")
    if type(value["schema_version"]) is not int or value["schema_version"] != 1:
        raise UpdateOutcomeError("update outcome schema version is unsupported")
    update_id = value["update_id"]
    commit = value["commit"]
    status = value["status"]
    if not isinstance(update_id, str) or not UPDATE_ID_RE.fullmatch(update_id):
        raise UpdateOutcomeError("update outcome id is invalid")
    if not isinstance(commit, str) or not COMMIT_RE.fullmatch(commit):
        raise UpdateOutcomeError("update outcome commit is invalid")
    if not isinstance(status, str) or status not in TERMINAL_STATUS:
        raise UpdateOutcomeError("update outcome status is invalid")
    timestamps = value["timestamps"]
    _exact_fields(timestamps, TIMESTAMP_FIELDS, "timestamps")
    started = _timestamp(timestamps["started_at"], "started_at")
    completed = _timestamp(timestamps["completed_at"], "completed_at")
    if datetime.fromisoformat(started[:-1] + "+00:00") > datetime.fromisoformat(completed[:-1] + "+00:00"):
        raise UpdateOutcomeError("update outcome timestamps are out of order")
    health = value["health"]
    _exact_fields(health, HEALTH_FIELDS, "health")
    if any(type(health[key]) is not bool for key in HEALTH_FIELDS):
        raise UpdateOutcomeError("update outcome health values are invalid")
    rollback = value["rollback"]
    if not isinstance(rollback, str) or rollback not in ROLLBACK_STATUS:
        raise UpdateOutcomeError("update outcome rollback status is invalid")
    expected_rollback = {"succeeded": "not_needed", "rolled_back": "completed"}.get(status)
    if expected_rollback is not None and rollback != expected_rollback:
        raise UpdateOutcomeError("update outcome rollback conflicts with terminal status")
    if status == "manual_recovery" and rollback not in {"failed", "not_attempted", "completed"}:
        raise UpdateOutcomeError("manual recovery outcome has an invalid rollback status")
    return {
        "schema_version": 1,
        "update_id": update_id,
        "commit": commit,
        "status": status,
        "timestamps": {"started_at": started, "completed_at": completed},
        "health": {key: health[key] for key in sorted(HEALTH_FIELDS)},
        "rollback": rollback,
    }


def update_event_data(outcome: dict[str, Any]) -> dict[str, Any]:
    checked = validate_update_outcome(outcome)
    return {key: checked[key] for key in ROOT_FIELDS if key != "schema_version"}


def _directory_accessible_by_runtime(
    info: os.stat_result, *, euid: int | None = None, groups: set[int] | None = None
) -> bool:
    """Accept only a root-owned, dedicated-group 0750 outbox.

    Explicit identity inputs keep the authorization boundary testable without
    changing the test process UID/GID. The service must be in the reader group;
    root ownership alone never grants the runtime a bypass.
    """
    effective_uid = os.geteuid() if euid is None else euid
    reader_groups = set(os.getgroups()) | {os.getegid()} if groups is None else groups
    return (
        stat.S_ISDIR(info.st_mode)
        and info.st_uid == 0
        and info.st_gid in reader_groups
        and stat.S_IMODE(info.st_mode) == 0o750
        and effective_uid != 0
    )


def _file_accessible_by_runtime(
    info: os.stat_result, *, euid: int | None = None, groups: set[int] | None = None
) -> bool:
    """Accept one-link root-owned 0440 records readable via the control group."""
    effective_uid = os.geteuid() if euid is None else euid
    reader_groups = set(os.getgroups()) | {os.getegid()} if groups is None else groups
    return (
        stat.S_ISREG(info.st_mode)
        and info.st_nlink == 1
        and info.st_uid == 0
        and info.st_gid in reader_groups
        and stat.S_IMODE(info.st_mode) == 0o440
        and effective_uid != 0
    )


def _parent_directory_trusted(info: os.stat_result, *, groups: set[int] | None = None) -> bool:
    reader_groups = set(os.getgroups()) | {os.getegid()} if groups is None else groups
    return (
        stat.S_ISDIR(info.st_mode)
        and info.st_uid == 0
        and info.st_gid in reader_groups
        and bool(info.st_mode & stat.S_IXGRP)
        and not info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
        and not info.st_mode & 0o007
    )


def _decode_object(raw: bytes) -> dict[str, Any]:
    def pairs(pairs_list: list[tuple[str, Any]]) -> dict[str, Any]:
        result = {}
        for key, item in pairs_list:
            if key in result:
                raise UpdateOutcomeError("update outcome contains duplicate fields")
            result[key] = item
        return result

    def reject_constant(_value: str):
        raise UpdateOutcomeError("update outcome contains invalid JSON constants")

    try:
        decoded = json.loads(raw.decode("utf-8"), object_pairs_hook=pairs, parse_constant=reject_constant)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise UpdateOutcomeError("update outcome is not valid UTF-8 JSON") from exc
    if not isinstance(decoded, dict):
        raise UpdateOutcomeError("update outcome must be an object")
    return decoded


def read_update_outbox() -> list[dict[str, Any]]:
    """Read a bounded set of immutable records from the one fixed local path."""
    root = UPDATE_OUTBOX_ROOT
    parent = root.parent
    try:
        parent_info = os.lstat(parent)
    except FileNotFoundError:
        return []
    if stat.S_ISLNK(parent_info.st_mode) or not stat.S_ISDIR(parent_info.st_mode):
        raise UpdateOutcomeError("update outcome parent directory is not trusted")
    if not _parent_directory_trusted(parent_info):
        raise UpdateOutcomeError("update outcome parent directory permissions are unsafe")
    try:
        directory_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise UpdateOutcomeError("update outcome outbox is unavailable") from exc
    try:
        directory_info = os.fstat(directory_fd)
        if not _directory_accessible_by_runtime(directory_info):
            raise UpdateOutcomeError("update outcome outbox ownership is unsafe")
        if directory_info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise UpdateOutcomeError("update outcome outbox is writable by another account")
        names = sorted(name for name in os.listdir(directory_fd) if name.endswith(".json"))
        if len(names) > MAX_OUTCOMES:
            raise UpdateOutcomeError("update outcome outbox exceeds its record limit")
        outcomes = []
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
        for name in names:
            update_id = name[:-5]
            stable_update_event_id(update_id)
            try:
                fd = os.open(name, flags, dir_fd=directory_fd)
            except OSError as exc:
                raise UpdateOutcomeError("update outcome record is unavailable") from exc
            try:
                info = os.fstat(fd)
                if not _file_accessible_by_runtime(info):
                    raise UpdateOutcomeError("update outcome record ownership is unsafe")
                with os.fdopen(fd, "rb", closefd=False) as handle:
                    raw = handle.read(MAX_OUTCOME_BYTES + 1)
                if len(raw) > MAX_OUTCOME_BYTES:
                    raise UpdateOutcomeError("update outcome record exceeds its size limit")
                outcome = validate_update_outcome(_decode_object(raw))
                if outcome["update_id"] != update_id:
                    raise UpdateOutcomeError("update outcome filename does not match its id")
                outcomes.append(outcome)
            finally:
                os.close(fd)
        return outcomes
    finally:
        os.close(directory_fd)


class UpdateDeliveryLedger:
    """Service-owned delivered-ID journal, deliberately outside the app DB snapshot."""

    def __init__(self, path: Path):
        self.path = Path(path)

    def _check_existing(self) -> bool:
        try:
            info = os.lstat(self.path)
        except FileNotFoundError:
            return False
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise UpdateOutcomeError("update delivery journal permissions are unsafe")
        return True

    def was_delivered(self, event_id: str) -> bool:
        if not self._check_existing():
            return False
        try:
            with sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=5.0) as db:
                db.execute("PRAGMA query_only=ON")
                row = db.execute("SELECT 1 FROM delivered_update_events WHERE event_id=?", (event_id,)).fetchone()
        except sqlite3.Error as exc:
            raise UpdateOutcomeError("update delivery journal is unavailable") from exc
        return row is not None

    def mark_delivered(self, event_id: str) -> None:
        if not isinstance(event_id, str) or not event_id.startswith("upd_") or len(event_id) != 68:
            raise UpdateOutcomeError("update event identifier is invalid")
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        parent_info = os.lstat(self.path.parent)
        if (
            not stat.S_ISDIR(parent_info.st_mode)
            or parent_info.st_uid != os.geteuid()
            or parent_info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
        ):
            raise UpdateOutcomeError("update delivery journal directory permissions are unsafe")
        if not self._check_existing():
            try:
                fd = os.open(
                    self.path,
                    os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC,
                    0o600,
                )
            except FileExistsError:
                pass
            else:
                os.close(fd)
        if not self._check_existing():
            raise UpdateOutcomeError("update delivery journal could not be created")
        with sqlite3.connect(self.path, timeout=5.0) as db:
            db.execute("PRAGMA synchronous=FULL")
            db.execute(
                "CREATE TABLE IF NOT EXISTS delivered_update_events ("
                "event_id TEXT PRIMARY KEY, delivered_at TEXT NOT NULL)"
            )
            db.execute(
                "INSERT OR IGNORE INTO delivered_update_events(event_id, delivered_at) "
                "VALUES(?,strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
                (event_id,),
            )
