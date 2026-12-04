from __future__ import annotations

import hashlib
import json
import os
import runpy
import shutil
import sqlite3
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
CIRun = _runner["CIRun"]
CIJob = _runner["CIJob"]
GitHubActionsClient = _runner["GitHubActionsClient"]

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
    paths = RunnerPaths(
        stage_root,
        pinned,
        os.getuid(),
        os.getuid(),
        state_root,
        outbox,
        tmp_path / "github-token",
    )

    class FakeCIClient:
        def __init__(self):
            self.run = CIRun(
                47372732357,
                "Beykus-Y/Jarvis-Core",
                "CI",
                COMMIT,
                "completed",
                "success",
                1,
                (CIJob("test (3.10)", "completed", "success"), CIJob("test (3.12)", "completed", "success")),
            )

        def get_run(self, run_id):
            assert run_id == 47372732357
            return self.run

    client = FakeCIClient()
    verifier = ReleaseVerifier(paths, clock=lambda: NOW, ci_client=client)
    return verifier, release_dir, paths, client


def test_verifies_exact_signed_local_release(signed_stage):
    verifier, _, _, _ = signed_stage
    release = verifier.verify("fixture-001")
    assert release.commit == COMMIT
    assert release.artifact_id == "jarvis_core.whl"
    assert release.artifact_sha256 == hashlib.sha256(b"fixture wheel bytes").hexdigest()
    assert release.approval_id == "approval-fixture-0001"
    assert release.ci_run.head_sha == COMMIT
    assert {job.name for job in release.ci_run.jobs} == {"test (3.10)", "test (3.12)"}


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("head_sha", "b" * 40, "commit does not match"),
        ("status", "in_progress", "pending"),
        ("conclusion", "failure", "did not succeed"),
        ("job_312", CIJob("test (3.12)", "completed", "skipped"), "pending, failed, or skipped"),
    ],
)
def test_ci_gate_rejects_wrong_sha_pending_failed_and_skipped(signed_stage, field, value, message):
    verifier, _, _, client = signed_stage
    run = client.run
    if field == "job_312":
        client.run = CIRun(
            run.run_id,
            run.repository,
            run.workflow_name,
            run.head_sha,
            run.status,
            run.conclusion,
            run.attempt,
            (run.jobs[0], value),
        )
    else:
        fields = {
            "head_sha": run.head_sha,
            "status": run.status,
            "conclusion": run.conclusion,
        }
        fields[field] = value
        client.run = CIRun(
            run.run_id,
            run.repository,
            run.workflow_name,
            fields["head_sha"],
            fields["status"],
            fields["conclusion"],
            run.attempt,
            run.jobs,
        )
    with pytest.raises(UpdateVerificationError, match=message):
        verifier.verify("fixture-001")


def test_ci_gate_rejects_wrong_repository_workflow_and_missing_required_job(signed_stage):
    verifier, _, _, client = signed_stage
    valid = client.run
    invalid_runs = [
        (
            CIRun(valid.run_id, "Beykus-Y/Other", valid.workflow_name, COMMIT, "completed", "success", 1, valid.jobs),
            "fixed repository",
        ),
        (
            CIRun(valid.run_id, valid.repository, "Other workflow", COMMIT, "completed", "success", 1, valid.jobs),
            "fixed repository CI workflow",
        ),
        (
            CIRun(
                valid.run_id, valid.repository, valid.workflow_name, COMMIT, "completed", "success", 1, valid.jobs[:1]
            ),
            "missing a required",
        ),
    ]
    for run, message in invalid_runs:
        client.run = run
        with pytest.raises(UpdateVerificationError, match=message):
            verifier.verify("fixture-001")


def test_github_client_queries_only_fixed_repository_run_and_jobs(monkeypatch):
    requests = []
    run_json = {
        "id": 12345,
        "repository": {"full_name": "Beykus-Y/Jarvis-Core"},
        "name": "CI",
        "head_sha": COMMIT,
        "status": "completed",
        "conclusion": "success",
        "run_attempt": 1,
    }
    jobs_json = {
        "total_count": 2,
        "jobs": [
            {"name": name, "status": "completed", "conclusion": "success"} for name in ("test (3.10)", "test (3.12)")
        ],
    }

    class Response:
        status = 200

        def __init__(self, payload):
            self.payload = json.dumps(payload).encode()

        def read(self, limit):
            return self.payload[:limit]

    class Connection:
        def __init__(self, host, timeout):
            assert host == "api.github.com"
            assert timeout == 10
            self.index = 0

        def request(self, method, path, headers):
            requests.append((method, path, headers))

        def getresponse(self):
            payload = (run_json, jobs_json, run_json)[len(requests) - 1]
            return Response(payload)

        def close(self):
            return None

    monkeypatch.setattr(_runner["http"].client, "HTTPSConnection", Connection)
    run = GitHubActionsClient("test_read_token").get_run(12345)
    assert run.head_sha == COMMIT
    assert [request[1] for request in requests] == [
        "/repos/Beykus-Y/Jarvis-Core/actions/runs/12345",
        "/repos/Beykus-Y/Jarvis-Core/actions/runs/12345/jobs?filter=latest&per_page=100",
        "/repos/Beykus-Y/Jarvis-Core/actions/runs/12345",
    ]
    assert all(request[0] == "GET" for request in requests)
    assert all(request[2]["Authorization"] == "Bearer test_read_token" for request in requests)


@pytest.mark.parametrize("token", ["", "token with spaces", "token\r\nInjected: yes"])
def test_github_client_rejects_malformed_token_header(token):
    with pytest.raises(UpdateVerificationError, match="token is invalid"):
        GitHubActionsClient(token)


def test_ci_token_file_requires_owner_only_mode(signed_stage):
    verifier, _, paths, _ = signed_stage
    token_path = paths.github_actions_token
    token_path.write_text("test_read_token")
    token_path.chmod(0o444)
    verifier.ci_client = None
    with pytest.raises(UpdateVerificationError, match="permissions"):
        verifier._ci_client()
    token_path.chmod(0o400)
    assert isinstance(verifier._ci_client(), GitHubActionsClient)


def test_rejects_digest_tampering_and_unknown_files(signed_stage):
    verifier, release_dir, _, _ = signed_stage
    artifact = release_dir / "jarvis_core.whl"
    release_dir.chmod(0o700)
    artifact.chmod(0o600)
    artifact.write_bytes(b"tampered")
    artifact.chmod(0o400)
    release_dir.chmod(0o500)
    with pytest.raises(UpdateVerificationError, match="digest"):
        verifier.verify("fixture-001")


def test_rejects_symlink_and_bad_stage_id(signed_stage, tmp_path: Path):
    verifier, release_dir, paths, _ = signed_stage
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
        self.fence_lost_at_health = False
        self.active_jobs = 1 if timeout else 0
        self.fenced: bool | None = False
        self.fail_release_fence = False
        self.fail_fence = False
        self.fence_lost_after_health = False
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
        if self.fence_lost_at_health:
            self.fenced = False
        fence_held = self.fenced is True
        if self.fence_lost_after_health:
            self.fenced = False
        return HealthReport(True, not self.fail_health, True, True, True, True, fence_held)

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
        if self.fail_release_fence:
            return False
        self.fenced = False
        return True


class SQLiteTransactionTarget(FixtureTarget):
    """Disposable file-level integration fixture, not a Jarvis/systemd service."""

    def __init__(self, root: Path, *, fail_health: bool = False):
        super().__init__(root, fail_health=fail_health)
        self.db_path = root / "control.sqlite"
        self.key_path = root / "owner-key.fixture"
        self.config_path = root / "service.env.fixture"
        self.backup_root = root / "backups"
        self.outbox_root = root / "update-outbox"
        self.backup_root.mkdir(mode=0o700)
        self.outbox_root.mkdir(mode=0o700)
        with sqlite3.connect(self.db_path) as db:
            db.execute("CREATE TABLE fixture_state (value TEXT NOT NULL)")
            db.execute("INSERT INTO fixture_state VALUES ('before')")
            db.execute("PRAGMA user_version = 4")
        self.key_path.write_bytes(b"test-only-private-key-copy")
        self.config_path.write_bytes(b"MODE=test-only\n")
        self.db_path.chmod(0o600)
        self.key_path.chmod(0o600)
        self.config_path.chmod(0o600)

    def backup(self):
        self.events.append("backup")
        backup_dir = self.backup_root / "backup-1"
        backup_dir.mkdir(mode=0o700)
        with sqlite3.connect(self.db_path) as source, sqlite3.connect(backup_dir / "control.sqlite") as dest:
            source.backup(dest)
        shutil.copyfile(self.key_path, backup_dir / "owner-key.fixture")
        shutil.copyfile(self.config_path, backup_dir / "service.env.fixture")
        for item in backup_dir.iterdir():
            item.chmod(0o600)
        self.backups.append("backup-1")
        return "backup-1"

    def migrate(self, release):
        self.events.append("migrate")
        with sqlite3.connect(self.db_path) as db:
            db.execute("PRAGMA user_version = 5")
        return True

    def health_check_under_fence(self):
        self.events.append("health_fenced")
        if self.fail_health:
            self.key_path.write_bytes(b"test-only-changed-key")
            self.config_path.write_bytes(b"MODE=changed\n")
        with sqlite3.connect(self.db_path) as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            integrity = db.execute("PRAGMA integrity_check").fetchone()[0]
        valid = (
            not self.fail_health
            and version == 5
            and integrity == "ok"
            and self.key_path.exists()
            and self.config_path.exists()
        )
        return HealthReport(valid, valid, valid, valid, valid, True, self.fenced is True)

    def restore_backup(self, backup_id):
        self.events.append("restore_backup")
        backup_dir = self.backup_root / backup_id
        with sqlite3.connect(backup_dir / "control.sqlite") as source, sqlite3.connect(self.db_path) as dest:
            source.backup(dest)
        shutil.copyfile(backup_dir / "owner-key.fixture", self.key_path)
        shutil.copyfile(backup_dir / "service.env.fixture", self.config_path)
        self.restored.append(backup_id)
        return True

    def enqueue_update_event(self, release, status):
        self.events.append(f"outbox:{status}")
        path = self.outbox_root / f"{release.commit}-{status}.json"
        temp_path = path.with_suffix(".tmp")
        with temp_path.open("xb") as handle:
            handle.write(canonical({"commit": release.commit, "status": status}))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
        directory_fd = os.open(self.outbox_root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        return True


def test_fake_transaction_orders_fence_backup_switch_health_outbox(signed_stage):
    verifier, _, paths, _ = signed_stage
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
        "outbox:ready_to_unfence",
        "unfence",
        "outbox:succeeded",
    ]


def test_sqlite_file_transaction_success_keeps_key_config_and_external_event(signed_stage):
    verifier, _, paths, _ = signed_stage
    release = verifier.verify("fixture-001")
    target_root = paths.approval_state_root.parent / "sqlite-success"
    target_root.mkdir(mode=0o700)
    target = SQLiteTransactionTarget(target_root)
    result = UpdateCoordinator(ReplayLedger(paths.approval_state_root, owner_uid=os.getuid())).apply_to_fake_target(
        release, target
    )
    with sqlite3.connect(target.db_path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 5
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert target.key_path.read_bytes() == b"test-only-private-key-copy"
    assert target.config_path.read_bytes() == b"MODE=test-only\n"
    event = target.outbox_root / f"{COMMIT}-succeeded.json"
    assert json.loads(event.read_text()) == {"commit": COMMIT, "status": "succeeded"}
    assert (target.outbox_root / f"{COMMIT}-ready_to_unfence.json").exists()
    assert result.status == "succeeded" and target.fenced is False


def test_sqlite_file_transaction_rolls_back_db_key_and_config_under_fence(signed_stage):
    verifier, _, paths, _ = signed_stage
    release = verifier.verify("fixture-001")
    target_root = paths.approval_state_root.parent / "sqlite-rollback"
    target_root.mkdir(mode=0o700)
    target = SQLiteTransactionTarget(target_root, fail_health=True)
    result = UpdateCoordinator(ReplayLedger(paths.approval_state_root, owner_uid=os.getuid())).apply_to_fake_target(
        release, target
    )
    with sqlite3.connect(target.db_path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 4
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert target.key_path.read_bytes() == b"test-only-private-key-copy"
    assert target.config_path.read_bytes() == b"MODE=test-only\n"
    event = target.outbox_root / f"{COMMIT}-rolled_back.json"
    assert json.loads(event.read_text()) == {"commit": COMMIT, "status": "rolled_back"}
    assert result.status == "rolled_back" and target.fenced is False


def test_drain_timeout_does_not_stop_jobs_or_restore_backup(signed_stage):
    verifier, _, paths, _ = signed_stage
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


def test_drain_timeout_with_unreleasable_fence_requires_manual_recovery(signed_stage):
    verifier, _, paths, _ = signed_stage
    release = verifier.verify("fixture-001")
    target_root = paths.approval_state_root.parent / "fake-drain-fence-stuck"
    target_root.mkdir(mode=0o700)
    target = FixtureTarget(target_root, timeout=True)
    target.fail_release_fence = True
    result = UpdateCoordinator(ReplayLedger(paths.approval_state_root, owner_uid=os.getuid())).apply_to_fake_target(
        release, target
    )
    assert result.status == "manual_recovery"
    assert target.active_jobs == 1
    assert target.fenced is True
    assert not target.backups and not target.restored


def test_replay_ticket_is_consumed_once(signed_stage):
    _, _, paths, _ = signed_stage
    ledger = ReplayLedger(paths.approval_state_root, owner_uid=os.getuid())
    consumed_at = NOW.isoformat().replace("+00:00", "Z")
    ledger.consume("approval-fixture-0001", consumed_at=consumed_at)
    with pytest.raises(UpdateVerificationError, match="already been consumed"):
        ledger.consume("approval-fixture-0001", consumed_at=consumed_at)


def test_unknown_fence_state_stops_for_manual_recovery(signed_stage):
    verifier, _, paths, _ = signed_stage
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
    verifier, _, paths, _ = signed_stage
    release = verifier.verify("fixture-001")
    target_root = paths.approval_state_root.parent / "fake-health-fail"
    target_root.mkdir(mode=0o700)
    target = FixtureTarget(target_root, fail_health=True)
    result = UpdateCoordinator(ReplayLedger(paths.approval_state_root, owner_uid=os.getuid())).apply_to_fake_target(
        release, target
    )
    assert result.status == "rolled_back"
    assert target.events[-4:] == ["restore_release", "restore_backup", "outbox:rolled_back", "unfence"]


def test_health_with_unconfirmed_write_fence_forces_manual_recovery_without_restore(signed_stage):
    verifier, _, paths, _ = signed_stage
    release = verifier.verify("fixture-001")
    target_root = paths.approval_state_root.parent / "fake-lost-fence"
    target_root.mkdir(mode=0o700)
    target = FixtureTarget(target_root)
    target.fence_lost_at_health = True
    result = UpdateCoordinator(ReplayLedger(paths.approval_state_root, owner_uid=os.getuid())).apply_to_fake_target(
        release, target
    )
    assert result.status == "manual_recovery"
    assert "restore_release" not in target.events
    assert "restore_backup" not in target.events


def test_fence_lost_after_health_does_not_claim_success_or_rollback(signed_stage):
    verifier, _, paths, _ = signed_stage
    release = verifier.verify("fixture-001")
    target_root = paths.approval_state_root.parent / "fake-fence-lost-after-health"
    target_root.mkdir(mode=0o700)
    target = FixtureTarget(target_root)
    target.fence_lost_after_health = True
    result = UpdateCoordinator(ReplayLedger(paths.approval_state_root, owner_uid=os.getuid())).apply_to_fake_target(
        release, target
    )
    assert result.status == "manual_recovery"
    assert "outbox:succeeded" not in target.events
    assert "restore_backup" not in target.events
