"""Portable bridge from durable updater outcomes to idempotent MCP Events.

This module defines a narrow integration contract only. It does not start the
MCP runtime, dispatch webhooks, or call an outbound service. The caller must
hold the runtime's normal-mode event admission lease while importing events.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import stat
import tempfile
from collections.abc import Mapping
from contextlib import AbstractContextManager, suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

if __package__:
    from .update_runner import (
        COMMIT_RE,
        UpdateVerificationError,
        _check_directory,
        _check_directory_chain,
        _decode_object,
        _exact_fields,
        _read_file,
    )
else:  # direct script/test fixture import from deploy/updater
    from update_runner import (
        COMMIT_RE,
        UpdateVerificationError,
        _check_directory,
        _check_directory_chain,
        _decode_object,
        _exact_fields,
        _read_file,
    )

OUTCOME_SCHEMA_VERSION = 1
OUTCOME_EVENT_NAME = "update.terminal"
MAX_OUTCOME_BYTES = 8 * 1024
UPDATE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{7,95}$")
HEALTH_FIELDS = frozenset({"database", "api", "mcp", "supervisor", "worker"})
TERMINAL_STATUS = frozenset({"succeeded", "rolled_back", "manual_recovery"})
ROLLBACK_STATUS = frozenset({"not_needed", "completed", "failed", "not_attempted"})
OUTCOME_ROOT_FIELDS = frozenset({"schema_version", "update_id", "commit", "status", "timestamps", "health", "rollback"})
TIMESTAMP_FIELDS = frozenset({"started_at", "completed_at"})


def stable_update_event_id(update_id: str) -> str:
    """Return a deterministic opaque MCP event id for one update invocation."""

    if not isinstance(update_id, str) or not UPDATE_ID_RE.fullmatch(update_id):
        raise UpdateVerificationError("update outcome id is invalid")
    digest = hashlib.sha256(b"jarvis-core-update-terminal\0" + update_id.encode("ascii")).hexdigest()
    return f"upd_{digest}"


def _validate_timestamp(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.endswith("Z") or len(value) > 32:
        raise UpdateVerificationError(f"update outcome {field} must be a bounded UTC timestamp")
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as exc:
        raise UpdateVerificationError(f"update outcome {field} is invalid") from exc
    if parsed.tzinfo != timezone.utc or parsed.isoformat(timespec="microseconds").replace("+00:00", "Z") != value:
        raise UpdateVerificationError(f"update outcome {field} is not canonical UTC")
    return value


def validate_outcome(value: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and copy the complete, privacy-limited terminal outcome schema."""

    if not isinstance(value, Mapping):
        raise UpdateVerificationError("update outcome must be an object")
    record = dict(value)
    _exact_fields(record, set(OUTCOME_ROOT_FIELDS), "update outcome")
    if type(record["schema_version"]) is not int or record["schema_version"] != OUTCOME_SCHEMA_VERSION:
        raise UpdateVerificationError("unsupported update outcome schema")
    update_id = record["update_id"]
    if not isinstance(update_id, str) or not UPDATE_ID_RE.fullmatch(update_id):
        raise UpdateVerificationError("update outcome id is invalid")
    commit = record["commit"]
    if not isinstance(commit, str) or not COMMIT_RE.fullmatch(commit):
        raise UpdateVerificationError("update outcome commit is invalid")
    if not isinstance(record["status"], str) or record["status"] not in TERMINAL_STATUS:
        raise UpdateVerificationError("update outcome status is not terminal")

    timestamps = record["timestamps"]
    if not isinstance(timestamps, dict):
        raise UpdateVerificationError("update outcome timestamps must be an object")
    _exact_fields(timestamps, set(TIMESTAMP_FIELDS), "update outcome timestamps")
    started = _validate_timestamp(timestamps["started_at"], "started_at")
    completed = _validate_timestamp(timestamps["completed_at"], "completed_at")
    if datetime.fromisoformat(started[:-1] + "+00:00") > datetime.fromisoformat(completed[:-1] + "+00:00"):
        raise UpdateVerificationError("update outcome timestamps are out of order")

    health = record["health"]
    if not isinstance(health, dict):
        raise UpdateVerificationError("update outcome health must be an object")
    _exact_fields(health, set(HEALTH_FIELDS), "update outcome health")
    if any(type(health[name]) is not bool for name in HEALTH_FIELDS):
        raise UpdateVerificationError("update outcome health fields must be booleans")

    rollback = record["rollback"]
    if not isinstance(rollback, str) or rollback not in ROLLBACK_STATUS:
        raise UpdateVerificationError("update outcome rollback status is invalid")
    expected_rollback = {"succeeded": "not_needed", "rolled_back": "completed"}.get(record["status"])
    if expected_rollback is not None and rollback != expected_rollback:
        raise UpdateVerificationError("update outcome rollback status conflicts with terminal status")
    if record["status"] == "manual_recovery" and rollback not in {"failed", "not_attempted", "completed"}:
        raise UpdateVerificationError("manual recovery outcome has an invalid rollback state")
    return {
        "schema_version": OUTCOME_SCHEMA_VERSION,
        "update_id": update_id,
        "commit": commit,
        "status": record["status"],
        "timestamps": {"started_at": started, "completed_at": completed},
        "health": {name: health[name] for name in sorted(HEALTH_FIELDS)},
        "rollback": rollback,
    }


@dataclass(frozen=True)
class TerminalOutcome:
    update_id: str
    commit: str
    status: str
    timestamps: dict[str, str]
    health: dict[str, bool]
    rollback: str

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> TerminalOutcome:
        checked = validate_outcome(value)
        return cls(
            update_id=checked["update_id"],
            commit=checked["commit"],
            status=checked["status"],
            timestamps=checked["timestamps"],
            health=checked["health"],
            rollback=checked["rollback"],
        )

    def as_mapping(self) -> dict[str, Any]:
        return validate_outcome(
            {
                "schema_version": OUTCOME_SCHEMA_VERSION,
                "update_id": self.update_id,
                "commit": self.commit,
                "status": self.status,
                "timestamps": self.timestamps,
                "health": self.health,
                "rollback": self.rollback,
            }
        )

    def event_data(self) -> dict[str, Any]:
        record = self.as_mapping()
        return {key: record[key] for key in OUTCOME_ROOT_FIELDS if key != "schema_version"}


class DurableOutcomeOutbox:
    """Immutable, fixed-root terminal records outside the rollback DB snapshot."""

    def __init__(self, root: Path, *, owner_uid: int, reader_gid: int | None = None):
        if not root.is_absolute() or ".." in root.parts:
            raise UpdateVerificationError("update outcome outbox root is not canonical")
        if reader_gid is not None and (type(reader_gid) is not int or reader_gid < 0):
            raise UpdateVerificationError("update outcome reader group id is invalid")
        if reader_gid is not None and owner_uid != 0:
            raise UpdateVerificationError("group-readable update outcomes require a root writer")
        self.root = root
        self.owner_uid = owner_uid
        self.reader_gid = reader_gid

    def _check_root(self) -> None:
        _check_directory_chain(self.root.parent, owner_uid=self.owner_uid)
        info = _check_directory(self.root, owner_uid=self.owner_uid, sealed=False)
        if self.reader_gid is not None and (info.st_gid != self.reader_gid or stat.S_IMODE(info.st_mode) != 0o750):
            raise UpdateVerificationError("update outcome directory is not root-owned with the approved reader group")

    def _path(self, update_id: str) -> Path:
        stable_update_event_id(update_id)
        return self.root / f"{update_id}.json"

    @staticmethod
    def _encode(outcome: TerminalOutcome) -> bytes:
        return json.dumps(outcome.as_mapping(), sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()

    def record(self, outcome: TerminalOutcome) -> Path:
        checked = TerminalOutcome.from_mapping(outcome.as_mapping())
        self._check_root()
        path = self._path(checked.update_id)
        data = self._encode(checked)
        lock_path = self.root / ".outcome.lock"
        lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            lock_info = os.fstat(lock_fd)
            if (
                not stat.S_ISREG(lock_info.st_mode)
                or lock_info.st_uid != self.owner_uid
                or lock_info.st_nlink != 1
                or lock_info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
            ):
                raise UpdateVerificationError("update outcome lock failed ownership checks")
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            self._check_root()
            if path.exists() or path.is_symlink():
                current = self.read(checked.update_id)
                if self._encode(current) != data:
                    raise UpdateVerificationError("update outcome id already has a different terminal record")
                return path

            fd, temp_name = tempfile.mkstemp(prefix=".outcome-", suffix=".tmp", dir=self.root)
            temp = Path(temp_name)
            try:
                with os.fdopen(fd, "wb", closefd=True) as handle:
                    handle.write(data)
                    handle.flush()
                    if self.reader_gid is None:
                        os.fchmod(handle.fileno(), 0o400)
                    else:
                        os.fchown(handle.fileno(), self.owner_uid, self.reader_gid)
                        os.fchmod(handle.fileno(), 0o440)
                    os.fsync(handle.fileno())
                os.replace(temp, path)
            finally:
                with suppress(FileNotFoundError):
                    temp.unlink()
            directory_fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
            return path
        finally:
            os.close(lock_fd)

    def read(self, update_id: str) -> TerminalOutcome:
        self._check_root()
        path = self._path(update_id)
        if self.reader_gid is not None:
            info = path.lstat()
            if (
                stat.S_ISLNK(info.st_mode)
                or not stat.S_ISREG(info.st_mode)
                or info.st_uid != self.owner_uid
                or info.st_gid != self.reader_gid
                or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != 0o440
            ):
                raise UpdateVerificationError("update outcome file failed approved reader-group ownership checks")
        raw = _read_file(path, owner_uid=self.owner_uid, max_bytes=MAX_OUTCOME_BYTES, immutable=True)
        parsed = _decode_object(raw, label="terminal update outcome")
        outcome = TerminalOutcome.from_mapping(parsed)
        if outcome.update_id != update_id:
            raise UpdateVerificationError("update outcome filename does not match its id")
        return outcome

    def read_all(self) -> list[TerminalOutcome]:
        self._check_root()
        outcomes: list[TerminalOutcome] = []
        for name in sorted(os.listdir(self.root)):
            if name.startswith(".outcome-") and name.endswith(".tmp"):
                continue
            if not name.endswith(".json"):
                continue
            update_id = name[:-5]
            if not UPDATE_ID_RE.fullmatch(update_id):
                raise UpdateVerificationError("update outcome directory contains an invalid record name")
            outcomes.append(self.read(update_id))
        return outcomes

    def preflight(self) -> None:
        """Validate the fixed outbox boundary before an update can drain work."""
        self._check_root()
        for name in os.listdir(self.root):
            if name == ".outcome.lock":
                path = self.root / name
                info = path.lstat()
                if (
                    stat.S_ISLNK(info.st_mode)
                    or not stat.S_ISREG(info.st_mode)
                    or info.st_uid != self.owner_uid
                    or info.st_nlink != 1
                    or stat.S_IMODE(info.st_mode) != 0o600
                ):
                    raise UpdateVerificationError("update outcome lock failed preflight ownership checks")
            elif name.endswith(".json"):
                self.read(name[:-5])
            else:
                raise UpdateVerificationError("update outbox contains an unexpected or incomplete entry")


class UpdateEventSink(Protocol):
    def import_update_event(self, *, event_id: str, name: str, data: dict[str, Any], occurred_at: str) -> bool:
        """Atomically persist event and authorized deliveries; dedupe by event_id."""


class MaintenanceAdmission(Protocol):
    def admission(self) -> AbstractContextManager[None]:
        """Use the runtime owner's cross-process gate transaction for event writes."""


class UpdateEventBridge:
    """Re-import durable outcomes after MCP resumes; safe to rerun after crashes."""

    def __init__(self, outbox: DurableOutcomeOutbox):
        self.outbox = outbox

    def import_pending(self, sink: UpdateEventSink, maintenance: MaintenanceAdmission) -> list[str]:
        imported: list[str] = []
        for outcome in self.outbox.read_all():
            event_id = stable_update_event_id(outcome.update_id)
            with maintenance.admission():
                sink.import_update_event(
                    event_id=event_id,
                    name=OUTCOME_EVENT_NAME,
                    data=outcome.event_data(),
                    occurred_at=outcome.timestamps["completed_at"],
                )
            imported.append(event_id)
        return imported
