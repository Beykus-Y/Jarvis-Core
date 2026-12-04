from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from deploy.updater.recovery_status import RecoveryPaths, inspect_recovery_status  # noqa: E402
from deploy.updater.update_event_bridge import DurableOutcomeOutbox, TerminalOutcome  # noqa: E402

UPDATE_ID = "update_12345678"
COMMIT = "b" * 40


def _paths(tmp_path: Path) -> RecoveryPaths:
    journal = tmp_path / "journal"
    maintenance = tmp_path / "state" / "maintenance.sqlite3"
    outbox = tmp_path / "outbox"
    journal.mkdir(mode=0o700)
    maintenance.parent.mkdir(mode=0o700)
    outbox.mkdir(mode=0o700)
    with sqlite3.connect(maintenance) as db:
        db.execute(
            "CREATE TABLE maintenance_state ("
            "singleton INTEGER PRIMARY KEY CHECK(singleton=1), "
            "mode TEXT NOT NULL, generation INTEGER NOT NULL, updated_at TEXT NOT NULL)"
        )
        db.execute(
            "CREATE TABLE maintenance_workers ("
            "token TEXT PRIMARY KEY, task_id TEXT NOT NULL, started_at TEXT NOT NULL, owner_pid INTEGER NOT NULL)"
        )
        db.execute("INSERT INTO maintenance_state VALUES (1, 'normal', 7, '2026-12-04T00:00:00.000000Z')")
    maintenance.chmod(0o600)
    marker = maintenance.with_suffix(maintenance.suffix + ".initialized")
    marker.write_bytes(b"1\n")
    marker.chmod(0o600)
    return RecoveryPaths(
        journal_root=journal,
        maintenance_db=maintenance,
        outbox_root=outbox,
        owner_uid=os.getuid(),
    )


def _write_journal(paths: RecoveryPaths, *, phase: str, generation: int = 7) -> Path:
    journal = paths.journal_root / f"{UPDATE_ID}.json"
    record = {
        "schema_version": 1,
        "update_id": UPDATE_ID,
        "commit": COMMIT,
        "phase": phase,
        "generation": generation,
        "backup_id": UPDATE_ID,
        "updated_at": "2026-12-04T00:01:00.000000Z",
    }
    journal.write_text(json.dumps(record, sort_keys=True, separators=(",", ":")))
    journal.chmod(0o600)
    return journal


def _terminal_outcome() -> TerminalOutcome:
    return TerminalOutcome.from_mapping(
        {
            "schema_version": 1,
            "update_id": UPDATE_ID,
            "commit": COMMIT,
            "status": "succeeded",
            "timestamps": {
                "started_at": "2026-12-04T00:00:00.000000Z",
                "completed_at": "2026-12-04T00:02:00.000000Z",
            },
            "health": {name: True for name in ("database", "api", "mcp", "supervisor", "worker")},
            "rollback": "not_needed",
        }
    )


def test_missing_terminal_after_resume_request_is_manual_and_read_only(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    journal = _write_journal(paths, phase="resume_requested")
    before = {
        path: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in (journal, paths.maintenance_db, paths.maintenance_db.with_suffix(".sqlite3.initialized"))
    }
    before_entries = {
        path: sorted(item.name for item in path.iterdir()) for path in (paths.journal_root, paths.outbox_root)
    }

    def forbidden_write(*_args, **_kwargs):
        raise AssertionError("read-only recovery inspection attempted an outbox write")

    monkeypatch.setattr(DurableOutcomeOutbox, "record", forbidden_write)
    result = inspect_recovery_status(UPDATE_ID, paths)

    assert result.classification == "manual_recovery_required"
    assert result.reason == "terminal_outcome_missing_after_update_progress"
    assert result.journal_phase == "resume_requested"
    assert result.maintenance_mode == "normal"
    assert result.maintenance_generation == 7
    assert result.writer_exclusivity == "unverified"
    assert result.terminal_outcome is None
    assert before == {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in before}
    assert before_entries == {path: sorted(item.name for item in path.iterdir()) for path in before_entries}


def test_missing_terminal_after_rollback_resume_is_not_claimed_as_rollback(tmp_path):
    paths = _paths(tmp_path)
    _write_journal(paths, phase="rollback_resume_requested")

    result = inspect_recovery_status(UPDATE_ID, paths)

    assert result.classification == "manual_recovery_required"
    assert result.journal_phase == "rollback_resume_requested"
    assert result.terminal_outcome is None


def test_existing_protected_terminal_record_is_reported_without_reconstruction(tmp_path):
    paths = _paths(tmp_path)
    _write_journal(paths, phase="resumed", generation=8)
    outbox = DurableOutcomeOutbox(paths.outbox_root, owner_uid=paths.owner_uid)
    outbox.record(_terminal_outcome())
    outcome_path = paths.outbox_root / f"{UPDATE_ID}.json"
    before = hashlib.sha256(outcome_path.read_bytes()).hexdigest()

    result = inspect_recovery_status(UPDATE_ID, paths)

    assert result.classification == "terminal_outcome_recorded"
    assert result.terminal_outcome is not None
    assert result.terminal_outcome["status"] == "succeeded"
    assert hashlib.sha256(outcome_path.read_bytes()).hexdigest() == before


def test_terminal_record_with_different_commit_is_manual_recovery(tmp_path):
    paths = _paths(tmp_path)
    _write_journal(paths, phase="resume_requested")
    outcome = _terminal_outcome().as_mapping()
    outcome["commit"] = "c" * 40
    outbox = DurableOutcomeOutbox(paths.outbox_root, owner_uid=paths.owner_uid)
    outbox.record(TerminalOutcome.from_mapping(outcome))

    result = inspect_recovery_status(UPDATE_ID, paths)

    assert result.classification == "manual_recovery_required"
    assert result.reason == "journal_and_terminal_commit_mismatch"
    assert result.terminal_outcome is None


def test_no_durable_records_is_indeterminate_not_success(tmp_path):
    paths = _paths(tmp_path)

    result = inspect_recovery_status(UPDATE_ID, paths)

    assert result.classification == "indeterminate"
    assert result.reason == "no_durable_update_evidence"
    assert result.terminal_outcome is None


def test_symlinked_journal_fails_closed_without_reading_target(tmp_path):
    paths = _paths(tmp_path)
    outside = tmp_path / "outside.json"
    outside.write_text("{}")
    (paths.journal_root / f"{UPDATE_ID}.json").symlink_to(outside)

    result = inspect_recovery_status(UPDATE_ID, paths)

    assert result.classification == "manual_recovery_required"
    assert result.reason == "journal_unavailable_or_invalid"
    assert result.terminal_outcome is None


def test_invalid_current_fence_keeps_missing_terminal_manual(tmp_path):
    paths = _paths(tmp_path)
    _write_journal(paths, phase="resume_requested")
    with sqlite3.connect(paths.maintenance_db) as db:
        db.execute("UPDATE maintenance_state SET mode='unknown' WHERE singleton=1")

    result = inspect_recovery_status(UPDATE_ID, paths)

    assert result.classification == "manual_recovery_required"
    assert result.reason == "maintenance_state_unavailable_or_invalid"
    assert result.maintenance_mode is None
    assert result.terminal_outcome is None
