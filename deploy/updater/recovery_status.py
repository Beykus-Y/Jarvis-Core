"""Read-only diagnostics for an updater interrupted across its resume boundary.

This module never resumes maintenance, restores files, consumes approvals, or
writes a terminal event. A journal without a terminal outbox record is
ambiguous, including ``resume_requested`` and ``rollback_resume_requested``;
report it for manual recovery instead of inferring a result.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from .update_event_bridge import DurableOutcomeOutbox
from .update_runner import (
    APPROVAL_ID_RE,
    COMMIT_RE,
    UpdateApplyDisabled,
    UpdateVerificationError,
    _check_directory,
    _check_directory_chain,
    _decode_object,
    _exact_fields,
    _parse_utc,
    _read_file,
)

SYSTEM_JOURNAL_ROOT = Path("/var/lib/jarvis-core-updater/apply-journal")
SYSTEM_OUTBOX_ROOT = Path("/var/lib/jarvis-core-updater/update-outbox")
MAX_JOURNAL_BYTES = 16 * 1024
MAX_MAINTENANCE_DB_BYTES = 4 * 1024 * 1024
_PHASES = frozenset(
    {
        "draining",
        "health_only",
        "backup_complete",
        "candidate_switched",
        "health_passed",
        "resume_requested",
        "resumed",
        "rollback_requested",
        "database_restored",
        "rollback_resume_requested",
        "rolled_back",
    }
)
_JOURNAL_FIELDS = {
    "schema_version",
    "update_id",
    "commit",
    "phase",
    "generation",
    "backup_id",
    "updated_at",
}
_MODES = {"normal", "draining", "health_only", "error"}


@dataclass(frozen=True)
class RecoveryPaths:
    """Fixed locations; control identity must be wired from trusted config."""

    journal_root: Path = SYSTEM_JOURNAL_ROOT
    maintenance_db: Path | None = None
    outbox_root: Path = SYSTEM_OUTBOX_ROOT
    journal_owner_uid: int = 0
    outbox_owner_uid: int = 0
    maintenance_owner_uid: int | None = None
    outbox_reader_gid: int | None = None


@dataclass(frozen=True)
class RecoveryStatus:
    update_id: str
    classification: str
    reason: str
    writer_exclusivity: str
    journal_phase: str | None
    commit: str | None
    maintenance_state_status: str
    maintenance_mode: str | None
    maintenance_generation: int | None
    terminal_outcome: dict[str, Any] | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "update_id": self.update_id,
            "classification": self.classification,
            "reason": self.reason,
            "writer_exclusivity": self.writer_exclusivity,
            "journal_phase": self.journal_phase,
            "commit": self.commit,
            "maintenance": {
                "status": self.maintenance_state_status,
                "mode": self.maintenance_mode,
                "generation": self.maintenance_generation,
            },
            "terminal_outcome": self.terminal_outcome,
        }


def _read_journal(paths: RecoveryPaths, update_id: str) -> dict[str, Any] | None:
    root = Path(paths.journal_root)
    _check_directory_chain(root, owner_uid=paths.journal_owner_uid)
    _check_directory(root, owner_uid=paths.journal_owner_uid, sealed=False)
    journal_path = root / f"{update_id}.json"
    try:
        journal_path.lstat()
    except FileNotFoundError:
        return None
    raw = _read_file(
        journal_path,
        owner_uid=paths.journal_owner_uid,
        max_bytes=MAX_JOURNAL_BYTES,
        immutable=False,
    )
    journal = _decode_object(raw, label="updater journal")
    _exact_fields(journal, _JOURNAL_FIELDS, "updater journal")
    if (
        type(journal["schema_version"]) is not int
        or journal["schema_version"] != 1
        or journal["update_id"] != update_id
        or not isinstance(journal["commit"], str)
        or not COMMIT_RE.fullmatch(journal["commit"])
        or not isinstance(journal["phase"], str)
        or journal["phase"] not in _PHASES
        or type(journal["generation"]) is not int
        or journal["generation"] < 0
    ):
        raise UpdateVerificationError("updater journal fields are invalid")
    backup_id = journal["backup_id"]
    if backup_id is not None and (not isinstance(backup_id, str) or not APPROVAL_ID_RE.fullmatch(backup_id)):
        raise UpdateVerificationError("updater journal backup id is invalid")
    _parse_utc(journal["updated_at"], "journal updated_at")
    return journal


def _read_maintenance_state(path: Path, *, owner_uid: int) -> tuple[str, int, str]:
    path = Path(path)
    _check_directory_chain(path.parent, owner_uid=owner_uid)
    marker = path.with_suffix(path.suffix + ".initialized")
    marker_bytes = _read_file(
        marker,
        owner_uid=owner_uid,
        max_bytes=32,
        immutable=False,
        required_mode=0o600,
    )
    if marker_bytes != b"1\n":
        raise UpdateVerificationError("maintenance initialization marker is invalid")
    _read_file(
        path,
        owner_uid=owner_uid,
        max_bytes=MAX_MAINTENANCE_DB_BYTES,
        immutable=False,
        required_mode=0o600,
    )
    try:
        connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only=ON")
        tables = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name IN ('maintenance_state','maintenance_workers')"
            )
        }
        if tables != {"maintenance_state", "maintenance_workers"}:
            raise UpdateVerificationError("maintenance state schema is incomplete")
        row = connection.execute(
            "SELECT mode,generation,updated_at FROM maintenance_state WHERE singleton=1"
        ).fetchone()
        if (
            row is None
            or row["mode"] not in _MODES
            or type(row["generation"]) is not int
            or row["generation"] < 0
            or not isinstance(row["updated_at"], str)
        ):
            raise UpdateVerificationError("maintenance state fields are invalid")
        _parse_utc(row["updated_at"], "maintenance updated_at")
        return str(row["mode"]), row["generation"], row["updated_at"]
    except sqlite3.Error as exc:
        raise UpdateVerificationError("maintenance state is unavailable or unreadable") from exc
    finally:
        if "connection" in locals():
            connection.close()


def _read_outcome(paths: RecoveryPaths, update_id: str) -> dict[str, Any] | None:
    root = Path(paths.outbox_root)
    _check_directory_chain(root.parent, owner_uid=paths.outbox_owner_uid)
    _check_directory(root, owner_uid=paths.outbox_owner_uid, sealed=False)
    outcome_path = root / f"{update_id}.json"
    try:
        outcome_path.lstat()
    except FileNotFoundError:
        return None
    outbox = DurableOutcomeOutbox(
        root,
        owner_uid=paths.outbox_owner_uid,
        reader_gid=paths.outbox_reader_gid,
    )
    outcome = outbox.read(update_id)
    return outcome.as_mapping()


def inspect_recovery_status(update_id: str, paths: RecoveryPaths | None = None) -> RecoveryStatus:
    """Read current fence, journal, and any existing terminal outcome only.

    An absent journal/outcome is not proof that no updater is active; this
    diagnostic intentionally does not acquire locks or attempt a terminal
    write. Consumers must treat unresolved states as manual recovery.
    """

    if not isinstance(update_id, str) or not APPROVAL_ID_RE.fullmatch(update_id):
        raise UpdateVerificationError("update id is invalid")
    selected = paths or RecoveryPaths()
    journal: dict[str, Any] | None = None
    outcome: dict[str, Any] | None = None
    maintenance_mode: str | None = None
    maintenance_generation: int | None = None
    maintenance_state_status = "unconfigured"
    journal_error: str | None = None
    outbox_error: str | None = None
    maintenance_error: str | None = None

    if paths is None:
        try:
            from .apply_adapter import approved_outbox_reader_gid

            selected = replace(selected, outbox_reader_gid=approved_outbox_reader_gid())
        except (KeyError, OSError, UpdateApplyDisabled, UpdateVerificationError, ValueError):
            outbox_error = "approved_outbox_reader_group_unavailable"

    try:
        journal = _read_journal(selected, update_id)
    except (OSError, UpdateVerificationError, ValueError, TypeError):
        journal_error = "journal_unavailable_or_invalid"
    if selected.maintenance_db is not None and selected.maintenance_owner_uid is not None:
        try:
            mode, generation, _updated_at = _read_maintenance_state(
                selected.maintenance_db,
                owner_uid=selected.maintenance_owner_uid,
            )
            maintenance_mode = mode
            maintenance_generation = generation
            maintenance_state_status = "observed"
        except (OSError, UpdateVerificationError, ValueError, TypeError):
            maintenance_error = "maintenance_state_unavailable_or_invalid"
            maintenance_state_status = "unavailable_or_invalid"
    else:
        maintenance_error = "maintenance_path_or_owner_identity_unconfigured"
    if paths is not None or selected.outbox_reader_gid is not None:
        try:
            outcome = _read_outcome(selected, update_id)
        except (OSError, UpdateVerificationError, ValueError, TypeError):
            outbox_error = outbox_error or "terminal_outcome_unavailable_or_invalid"

    terminal_conflict = False
    if outcome is not None and journal is not None and outcome["commit"] != journal["commit"]:
        terminal_conflict = True
    phase = journal["phase"] if journal is not None else None
    commit = journal["commit"] if journal is not None else (outcome["commit"] if outcome else None)
    if outcome is not None and not terminal_conflict:
        classification = "terminal_outcome_recorded"
        notes = ["existing_protected_terminal_record"]
        if maintenance_error:
            notes.append(maintenance_error)
        if journal_error:
            notes.append(journal_error)
        if outbox_error:
            notes.append(outbox_error)
        reason = ";".join(notes)
    elif journal is not None or journal_error or terminal_conflict:
        classification = "manual_recovery_required"
        reasons = []
        if terminal_conflict:
            reasons.append("journal_and_terminal_commit_mismatch")
        if journal_error:
            reasons.append(journal_error)
        if outbox_error:
            reasons.append(outbox_error)
        if outcome is None and not reasons:
            reasons.append("terminal_outcome_missing_after_update_progress")
        if maintenance_error:
            reasons.append(maintenance_error)
        reason = ";".join(reasons)
    else:
        classification = "indeterminate"
        reason = maintenance_error or outbox_error or "no_durable_update_evidence"

    return RecoveryStatus(
        update_id=update_id,
        classification=classification,
        reason=reason,
        writer_exclusivity="unverified",
        journal_phase=phase,
        commit=commit,
        maintenance_state_status=maintenance_state_status,
        maintenance_mode=maintenance_mode,
        maintenance_generation=maintenance_generation,
        terminal_outcome=outcome,
    )
