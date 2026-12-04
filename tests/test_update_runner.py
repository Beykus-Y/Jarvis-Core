from __future__ import annotations

import hashlib
import json
import os
import runpy
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

_runner = runpy.run_path(str(Path(__file__).resolve().parents[1] / "deploy/updater/update_runner.py"))
APPROVAL_NAME = _runner["APPROVAL_NAME"]
APPROVAL_SIGNATURE_NAME = _runner["APPROVAL_SIGNATURE_NAME"]
MANIFEST_NAME = _runner["MANIFEST_NAME"]
MANIFEST_SIGNATURE_NAME = _runner["MANIFEST_SIGNATURE_NAME"]
HealthReport = _runner["HealthReport"]
ReleaseVerifier = _runner["ReleaseVerifier"]
ReplayLedger = _runner["ReplayLedger"]
RunnerPaths = _runner["RunnerPaths"]
UpdateCoordinator = _runner["UpdateCoordinator"]
UpdateVerificationError = _runner["UpdateVerificationError"]

NOW = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)
COMMIT = "a" * 40


def canonical(value: dict) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


@pytest.fixture
def signed_stage(tmp_path: Path):
    owner = Ed25519PrivateKey.generate()
    stage_root = tmp_path / "staged"
    release_dir = stage_root / "fixture-001"
    key_dir = tmp_path / "etc"
    state_root = tmp_path / "state"
    outbox = tmp_path / "outbox"
    for path in (stage_root, release_dir, key_dir, state_root, outbox):
        path.mkdir(parents=True, exist_ok=True)
        path.chmod(0o700)
    pub = owner.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    pinned = key_dir / "owner-ed25519.pub"
    pinned.write_bytes(pub)
    pinned.chmod(0o400)
    artifact = b"fixture wheel bytes"
    artifact_hash = hashlib.sha256(artifact).hexdigest()
    manifest = {
        "schema_version": 1,
        "repository": "Beykus-Y/Jarvis-Core",
        "commit": COMMIT,
        "artifact": {"id": "jarvis_core.whl", "sha256": artifact_hash},
        "attestations": {
            "ci": {"run_id": 47372732357, "conclusion": "success"},
            "schema_migration": {"from": "4", "to": "5", "fixture_result": "passed"},
            "backup_rollback_plan": "Restore sealed fixture backup before opening writes.",
        },
    }
    manifest_bytes = canonical(manifest)
    approval = {
        "schema_version": 1,
        "approval_id": "approval-fixture-0001",
        "repository": "Beykus-Y/Jarvis-Core",
        "commit": COMMIT,
        "artifact_sha256": artifact_hash,
        "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
        "issued_at": (NOW - timedelta(minutes=1)).isoformat().replace("+00:00", "Z"),
        "expires_at": (NOW + timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
    }
    files = {
        MANIFEST_NAME: manifest_bytes,
        MANIFEST_SIGNATURE_NAME: owner.sign(manifest_bytes),
        APPROVAL_NAME: canonical(approval),
        APPROVAL_SIGNATURE_NAME: owner.sign(canonical(approval)),
        "jarvis_core.whl": artifact,
    }
    for name, data in files.items():
        file = release_dir / name
        file.write_bytes(data)
        file.chmod(0o400)
    release_dir.chmod(0o500)
    paths = RunnerPaths(stage_root, pinned, os.getuid(), os.getuid(), state_root, outbox)
    verifier = ReleaseVerifier(paths, clock=lambda: NOW)
    return verifier, release_dir, paths


def test_verifies_exact_signed_local_release(signed_stage):
    verifier, _, _ = signed_stage
    release = verifier.verify("fixture-001")
    assert release.commit == COMMIT
    assert release.artifact_id == "jarvis_core.whl"
    assert release.artifact_sha256 == hashlib.sha256(b"fixture wheel bytes").hexdigest()
    assert release.approval_id == "approval-fixture-0001"


def test_rejects_digest_tampering_and_unknown_files(signed_stage):
    verifier, release_dir, _ = signed_stage
    artifact = release_dir / "jarvis_core.whl"
    release_dir.chmod(0o700)
    artifact.chmod(0o600)
    artifact.write_bytes(b"tampered")
    artifact.chmod(0o400)
    release_dir.chmod(0o500)
    with pytest.raises(UpdateVerificationError, match="digest"):
        verifier.verify("fixture-001")


def test_rejects_symlink_and_bad_stage_id(signed_stage, tmp_path: Path):
    verifier, release_dir, paths = signed_stage
    release_dir.chmod(0o700)
    (release_dir / "manifest-link").symlink_to(release_dir / MANIFEST_NAME)
    release_dir.chmod(0o500)
    with pytest.raises(UpdateVerificationError, match="unknown files"):
        verifier.verify("fixture-001")
    with pytest.raises(UpdateVerificationError, match="stage id"):
        verifier.verify("../fixture-001")


class FixtureTarget:
    def __init__(self, root: Path, *, timeout: bool = False, fail_health: bool = False):
        self.root = root
        self.events: list[str] = []
        self.timeout = timeout
        self.fail_health = fail_health
        self.active_jobs = 1 if timeout else 0
        self.fenced: bool | None = False
        self.fail_fence = False
        self.backups: list[str] = []
        self.restored: list[str] = []
        (root / "active-release.json").write_text(canonical({"commit": "b" * 40}).decode())
        (root / "active-release.json").chmod(0o600)

    def fence_writes(self):
        self.events.append("fence")
        if self.fail_fence:
            self.fenced = None
            return False
        self.fenced = True
        return True

    def wait_quiescent(self, timeout_seconds):
        self.events.append("drain")
        assert timeout_seconds > 0
        return self.active_jobs == 0

    def stop_writers(self):
        self.events.append("stop_writers")
        return True

    def backup(self):
        self.events.append("backup")
        self.backups.append("backup-1")
        return "backup-1"

    def migrate(self, release):
        self.events.append("migrate")
        return True

    def stage_release(self, release):
        self.events.append("stage")
        return True

    def switch_atomically(self, commit):
        self.events.append("switch")
        (self.root / "active-release.json").write_text(canonical({"commit": commit}).decode())
        (self.root / "active-release.json").chmod(0o600)
        return True

    def restart_under_fence(self):
        self.events.append("restart_fenced")
        return True

    def health_check_under_fence(self):
        self.events.append("health_fenced")
        return HealthReport(True, True, True, True, True, True, not self.fail_health)

    def fence_state(self):
        return self.fenced

    def restore_backup(self, backup_id):
        self.events.append("restore_backup")
        self.restored.append(backup_id)
        return True

    def restore_release(self, previous_commit):
        self.events.append("restore_release")
        (self.root / "active-release.json").write_text(canonical({"commit": previous_commit}).decode())
        (self.root / "active-release.json").chmod(0o600)
        return True

    def enqueue_update_event(self, release, status):
        self.events.append(f"outbox:{status}")
        return True

    def release_fence(self):
        self.events.append("unfence")
        self.fenced = False
        return True


def test_fake_transaction_orders_fence_backup_switch_health_outbox(signed_stage):
    verifier, _, paths = signed_stage
    release = verifier.verify("fixture-001")
    target_root = paths.approval_state_root.parent / "fake-target"
    target_root.mkdir(mode=0o700)
    target = FixtureTarget(target_root)
    result = UpdateCoordinator(ReplayLedger(paths.approval_state_root, owner_uid=os.getuid())).apply_to_fake_target(
        release, target
    )
    assert result.status == "succeeded"
    assert target.events == [
        "fence",
        "drain",
        "stop_writers",
        "backup",
        "migrate",
        "stage",
        "switch",
        "restart_fenced",
        "health_fenced",
        "outbox:succeeded",
        "unfence",
    ]


def test_drain_timeout_does_not_stop_jobs_or_restore_backup(signed_stage):
    verifier, _, paths = signed_stage
    release = verifier.verify("fixture-001")
    target_root = paths.approval_state_root.parent / "fake-timeout"
    target_root.mkdir(mode=0o700)
    target = FixtureTarget(target_root, timeout=True)
    result = UpdateCoordinator(ReplayLedger(paths.approval_state_root, owner_uid=os.getuid())).apply_to_fake_target(
        release, target
    )
    assert result.status == "aborted"
    assert target.active_jobs == 1
    assert target.events == ["fence", "drain", "unfence"]
    assert not target.backups and not target.restored


def test_replay_ticket_is_consumed_once(signed_stage):
    _, _, paths = signed_stage
    ledger = ReplayLedger(paths.approval_state_root, owner_uid=os.getuid())
    consumed_at = NOW.isoformat().replace("+00:00", "Z")
    ledger.consume("approval-fixture-0001", consumed_at=consumed_at)
    with pytest.raises(UpdateVerificationError, match="already been consumed"):
        ledger.consume("approval-fixture-0001", consumed_at=consumed_at)


def test_unknown_fence_state_stops_for_manual_recovery(signed_stage):
    verifier, _, paths = signed_stage
    release = verifier.verify("fixture-001")
    target_root = paths.approval_state_root.parent / "fake-unknown-fence"
    target_root.mkdir(mode=0o700)
    target = FixtureTarget(target_root)
    target.fail_fence = True
    result = UpdateCoordinator(ReplayLedger(paths.approval_state_root, owner_uid=os.getuid())).apply_to_fake_target(
        release, target
    )
    assert result.status == "manual_recovery"
    assert target.events == ["fence"]
    assert not target.backups and not target.restored


def test_failure_while_fenced_rolls_back_before_reopening(signed_stage):
    verifier, _, paths = signed_stage
    release = verifier.verify("fixture-001")
    target_root = paths.approval_state_root.parent / "fake-health-fail"
    target_root.mkdir(mode=0o700)
    target = FixtureTarget(target_root, fail_health=True)
    result = UpdateCoordinator(ReplayLedger(paths.approval_state_root, owner_uid=os.getuid())).apply_to_fake_target(
        release, target
    )
    assert result.status == "rolled_back"
    assert target.events[-4:] == ["restore_release", "restore_backup", "outbox:rolled_back", "unfence"]
