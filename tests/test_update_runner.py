from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import runpy
import secrets
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

_updater_dir = Path(__file__).resolve().parents[1] / "deploy/updater"
sys.path.insert(0, str(_updater_dir))
_runner = runpy.run_path(str(_updater_dir / "update_runner.py"))
_bridge = runpy.run_path(str(_updater_dir / "update_event_bridge.py"))
APPROVAL_NAME = _runner["APPROVAL_NAME"]
APPROVAL_SIGNATURE_NAME = _runner["APPROVAL_SIGNATURE_NAME"]
MANIFEST_NAME = _runner["MANIFEST_NAME"]
MANIFEST_SIGNATURE_NAME = _runner["MANIFEST_SIGNATURE_NAME"]
HealthReport = _runner["HealthReport"]
MaintenanceSnapshot = _runner["MaintenanceSnapshot"]
ReleaseVerifier = _runner["ReleaseVerifier"]
ReplayLedger = _runner["ReplayLedger"]
RunnerPaths = _runner["RunnerPaths"]
UpdateCoordinator = _runner["UpdateCoordinator"]
UpdateVerificationError = _runner["UpdateVerificationError"]
BridgeVerificationError = _bridge["UpdateVerificationError"]
CIRun = _runner["CIRun"]
CIJob = _runner["CIJob"]
GitHubActionsClient = _runner["GitHubActionsClient"]
fake_current_commit = _runner["_fake_current_commit"]
OUTCOME_EVENT_NAME = _bridge["OUTCOME_EVENT_NAME"]
DurableOutcomeOutbox = _bridge["DurableOutcomeOutbox"]
TerminalOutcome = _bridge["TerminalOutcome"]
UpdateEventBridge = _bridge["UpdateEventBridge"]
stable_update_event_id = _bridge["stable_update_event_id"]
validate_outcome = _bridge["validate_outcome"]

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
                (
                    CIJob("test (3.10)", "completed", "success"),
                    CIJob("test (3.12)", "completed", "success"),
                    CIJob("package-candidate", "completed", "success"),
                ),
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
    assert {job.name for job in release.ci_run.jobs} == {"test (3.10)", "test (3.12)", "package-candidate"}


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("head_sha", "b" * 40, "commit does not match"),
        ("status", "in_progress", "pending"),
        ("conclusion", "failure", "did not succeed"),
        ("job_312", CIJob("test (3.12)", "completed", "skipped"), "pending, failed, or skipped"),
        (
            "job_package",
            CIJob("package-candidate", "completed", "failure"),
            "pending, failed, or skipped",
        ),
        (
            "job_package",
            CIJob("package-candidate", "completed", "skipped"),
            "pending, failed, or skipped",
        ),
        (
            "job_package",
            CIJob("package-candidate", "in_progress", None),
            "pending, failed, or skipped",
        ),
    ],
)
def test_ci_gate_rejects_wrong_sha_pending_failed_and_skipped(signed_stage, field, value, message):
    verifier, _, _, client = signed_stage
    run = client.run
    if field in {"job_312", "job_package"}:
        index = 1 if field == "job_312" else 2
        client.run = CIRun(
            run.run_id,
            run.repository,
            run.workflow_name,
            run.head_sha,
            run.status,
            run.conclusion,
            run.attempt,
            tuple(job if position != index else value for position, job in enumerate(run.jobs)),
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
        (
            CIRun(
                valid.run_id,
                valid.repository,
                valid.workflow_name,
                COMMIT,
                "completed",
                "success",
                1,
                tuple(job for job in valid.jobs if job.name != "package-candidate"),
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
        "total_count": 3,
        "jobs": [
            {"name": name, "status": "completed", "conclusion": "success"}
            for name in ("test (3.10)", "test (3.12)", "package-candidate")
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
        self.fence_generation = 0
        self.fence_mode = "normal"
        self.active_tasks_known = True
        self.snapshot_reads = 0
        self.snapshot_fault_at: int | None = None
        self.snapshot_fault: str | None = None
        self.fence_state_response: bool | None = None
        self.override_fence_state_response = False
        self.lose_fence_after_release_restore = False
        self.backups: list[str] = []
        self.restored: list[str] = []
        self._write_release_pointer("b" * 40)

    def _write_release_pointer(self, commit: str | None):
        pointer = self.root / "active-release.json"
        temp_path = self.root / ".active-release.json.tmp"
        with temp_path.open("wb") as handle:
            handle.write(canonical({"commit": commit}))
            handle.flush()
            os.fsync(handle.fileno())
        temp_path.chmod(0o600)
        os.replace(temp_path, pointer)
        dir_fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)

    def fence_writes(self):
        self.events.append("fence")
        if self.fail_fence:
            self.fenced = None
            self.fence_mode = "error"
            return False
        self.fenced = True
        self.fence_generation += 1
        self.fence_mode = "draining"
        return True

    def wait_quiescent(self, timeout_seconds):
        self.events.append("drain")
        assert timeout_seconds > 0
        if self.active_jobs != 0:
            return False
        self.fence_mode = "health_only"
        return True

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
        self._write_release_pointer(commit)
        return True

    def restart_under_fence(self):
        self.events.append("restart_fenced")
        return True

    def health_check_under_fence(self):
        self.events.append("health_fenced")
        if self.fence_lost_at_health:
            self.fenced = False
            self.fence_generation += 1
            self.fence_mode = "normal"
        fence_held = self.fenced is True
        if self.fence_lost_after_health:
            self.fenced = False
            self.fence_generation += 1
            self.fence_mode = "normal"
        return HealthReport(True, not self.fail_health, True, True, True, True, fence_held)

    def fence_state(self):
        if self.override_fence_state_response:
            return self.fence_state_response
        return self.fenced

    def maintenance_snapshot(self):
        self.snapshot_reads += 1
        if self.snapshot_fault_at == self.snapshot_reads:
            if self.snapshot_fault == "unknown":
                return None
            if self.snapshot_fault == "normal":
                self.fence_mode = "normal"
                self.fenced = False
                self.fence_generation += 1
            if self.snapshot_fault == "active_unknown":
                self.active_tasks_known = False
            if self.snapshot_fault == "active_nonzero":
                self.active_jobs = 1
        return MaintenanceSnapshot(
            self.fence_mode,
            self.fence_generation,
            self.active_jobs,
            self.active_tasks_known,
            self.fence_mode != "health_only",
        )

    def restore_backup(self, backup_id):
        self.events.append("restore_backup")
        self.restored.append(backup_id)
        return True

    def restore_release(self, previous_commit):
        self.events.append("restore_release")
        self._write_release_pointer(previous_commit)
        if self.lose_fence_after_release_restore:
            self.fence_mode = "normal"
            self.fenced = False
            self.fence_generation += 1
        return True

    def enqueue_update_event(self, release, status):
        self.events.append(f"outbox:{status}")
        return True

    def release_fence(self):
        self.events.append("unfence")
        if self.fail_release_fence:
            return False
        self.fenced = False
        self.fence_mode = "normal"
        self.fence_generation += 1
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


class CurrentDevProcessStack:
    """Three real current-DEV processes on loopback; deliberately not systemd."""

    def __init__(self, root: Path):
        self.root = root
        self.data_dir = root / "app-data"
        self.worker_root = root / "worker-root"
        self.home = root / "home"
        self.logs = root / "logs"
        for directory in (self.data_dir, self.worker_root, self.home, self.logs):
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            self.port = listener.getsockname()[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.mcp_url = self.base_url + "/mcp"
        self.database_path = self.data_dir / "jarvis.db"
        self.password = "test-only-process-stack-password"
        from jarvis_core.auth import hash_password

        self.password_hash = hash_password(self.password)
        self.processes: dict[str, subprocess.Popen] = {}
        self.log_handles = []
        self.access_token: str | None = None

    def __enter__(self):
        try:
            return self._start()
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def _start(self):
        self._start_process(
            "mcp",
            [
                sys.executable,
                "-m",
                "jarvis_core.cli",
                "serve",
                "--host",
                "127.0.0.1",
                "--port",
                str(self.port),
                "--data-dir",
                str(self.data_dir),
                "--db-path",
                str(self.database_path),
                "--public-base-url",
                self.base_url,
                "--auth-mode",
                "oauth",
            ],
        )
        self._wait_for(self._tcp_ready, timeout=15, label="MCP process listening")
        self._start_process(
            "supervisor",
            [
                sys.executable,
                "-m",
                "jarvis_core.cli",
                "supervisor",
                "--data-dir",
                str(self.data_dir),
                "--db-path",
                str(self.database_path),
            ],
        )
        self._start_process(
            "worker",
            [
                sys.executable,
                "-m",
                "jarvis_core.cli",
                "agent-worker",
                "--worker-root",
                str(self.worker_root),
            ],
        )
        self._wait_for(
            lambda: (self.data_dir / "supervisor.lock").is_file() and (self.worker_root / "worker.lock").is_file(),
            timeout=15,
            label="supervisor and worker locks",
        )
        self.assert_alive()
        self.access_token = asyncio.run(self._authenticate_and_ping())
        return self

    def __exit__(self, _exc_type, _exc, _traceback):
        for name in ("worker", "supervisor", "mcp"):
            process = self.processes.get(name)
            if process is None or process.poll() is not None:
                continue
            process.send_signal(signal.SIGTERM)
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        for handle in self.log_handles:
            handle.close()

    def _start_process(self, name: str, argv: list[str]) -> None:
        safe_env = {
            "HOME": str(self.home),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
            "PYTHONUNBUFFERED": "1",
            "JARVIS_DATA_DIR": str(self.data_dir),
            "JARVIS_DB_PATH": str(self.database_path),
            "JARVIS_WORKER_ROOT": str(self.worker_root),
            "JARVIS_AUTH_MODE": "oauth",
            "JARVIS_OAUTH_PASSWORD_HASH": self.password_hash,
            "JARVIS_PORT": str(self.port),
            "JARVIS_OPENCODE_BIN": sys.executable,
            "JARVIS_SUPERVISOR_POLL_SECONDS": "0.05",
            "JARVIS_WORKER_POLL_SECONDS": "0.05",
            "JARVIS_LOG_LEVEL": "WARNING",
        }
        log = (self.logs / f"{name}.log").open("wb")
        self.log_handles.append(log)
        self.processes[name] = subprocess.Popen(
            argv,
            cwd=Path(__file__).resolve().parents[1],
            env=safe_env,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            close_fds=True,
        )

    def _tcp_ready(self) -> bool:
        process = self.processes.get("mcp")
        if process is None or process.poll() is not None:
            return False
        try:
            with socket.create_connection(("127.0.0.1", self.port), timeout=0.2):
                return True
        except OSError:
            return False

    def _wait_for(self, predicate, *, timeout: float, label: str) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.assert_alive()
            if predicate():
                return
            time.sleep(0.025)
        raise AssertionError(f"Timed out waiting for {label}")

    def assert_alive(self) -> None:
        for name, process in self.processes.items():
            if process.poll() is not None:
                log_path = self.logs / f"{name}.log"
                detail = log_path.read_text(errors="replace")[-2000:]
                raise AssertionError(f"{name} process exited ({process.returncode}): {detail}")

    def authenticated_ping(self) -> bool:
        if not self.access_token:
            return False
        self.assert_alive()
        return asyncio.run(self._ping(self.access_token))

    async def _authenticate_and_ping(self, scope: str = "jarvis.read") -> str:
        async with httpx2.AsyncClient(timeout=5, follow_redirects=False) as http:
            unauthenticated = await self._rpc_ping(http, None)
            if unauthenticated.status_code != 401:
                raise AssertionError("OAuth MCP endpoint did not reject an unauthenticated health call")
            redirect_uri = "http://127.0.0.1:49152/test-callback"
            registration = await http.post(
                self.base_url + "/register",
                json={
                    "client_name": "local process integration fixture",
                    "redirect_uris": [redirect_uri],
                    "token_endpoint_auth_method": "none",
                    "grant_types": ["authorization_code", "refresh_token"],
                    "response_types": ["code"],
                    "scope": scope,
                },
            )
            assert registration.status_code == 201, registration.text
            client_id = registration.json()["client_id"]
            verifier = secrets.token_urlsafe(48)
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
            authorization = await http.get(
                self.base_url + "/authorize",
                params={
                    "response_type": "code",
                    "client_id": client_id,
                    "redirect_uri": redirect_uri,
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "state": "process-fixture",
                    "scope": scope,
                    "resource": self.mcp_url,
                },
            )
            assert authorization.status_code == 302, authorization.text
            login_url = authorization.headers["location"]
            login_page = await http.get(login_url)
            assert login_page.status_code == 200, login_page.text
            request_id = parse_qs(urlsplit(login_url).query)["request_id"][0]
            login = await http.post(
                self.base_url + "/oauth/login",
                data={"request_id": request_id, "password": self.password},
            )
            assert login.status_code == 303, login.text
            code = parse_qs(urlsplit(login.headers["location"]).query)["code"][0]
            exchange = await http.post(
                self.base_url + "/token",
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": redirect_uri,
                    "client_id": client_id,
                    "code_verifier": verifier,
                },
            )
            assert exchange.status_code == 200, exchange.text
            token = exchange.json()["access_token"]
            assert await self._ping(token, http=http), getattr(self, "last_ping_failure", "no MCP ping response")
            return token

    async def _rpc_ping(self, http, token: str | None):
        headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "Mcp-Protocol-Version": "2026-07-28",
            "Mcp-Method": "tools/call",
            "Mcp-Name": "ping",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return await http.post(
            self.mcp_url,
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "ping",
                    "arguments": {},
                    "_meta": {
                        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                        "io.modelcontextprotocol/clientCapabilities": {},
                    },
                },
            },
        )

    async def _rpc_tool_call(self, token: str, name: str, arguments: dict | None = None) -> dict:
        async with httpx2.AsyncClient(timeout=10) as http:
            response = await http.post(
                self.mcp_url,
                headers={
                    "Accept": "application/json, text/event-stream",
                    "Content-Type": "application/json",
                    "Mcp-Protocol-Version": "2026-07-28",
                    "Mcp-Method": "tools/call",
                    "Mcp-Name": name,
                    "Authorization": f"Bearer {token}",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 7,
                    "method": "tools/call",
                    "params": {
                        "name": name,
                        "arguments": arguments or {},
                        "_meta": {
                            "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                            "io.modelcontextprotocol/clientCapabilities": {},
                        },
                    },
                },
            )
        assert response.status_code == 200, response.text
        if response.headers.get("content-type", "").startswith("text/event-stream"):
            payload = next(
                json.loads(line[5:].strip()) for line in response.text.splitlines() if line.startswith("data:")
            )
        else:
            payload = response.json()
        return payload

    async def _ping(self, token: str, *, http=None) -> bool:
        if http is None:
            async with httpx2.AsyncClient(timeout=5) as client:
                response = await self._rpc_ping(client, token)
        else:
            response = await self._rpc_ping(http, token)
        if response.status_code != 200:
            self.last_ping_failure = f"HTTP {response.status_code}: {response.text[:500]}"
            return False
        if response.headers.get("content-type", "").startswith("text/event-stream"):
            for line in response.text.splitlines():
                if line.startswith("data:"):
                    payload = json.loads(line[5:].strip())
                    status = payload.get("result", {}).get("structuredContent", {}).get("status")
                    self.last_ping_failure = f"MCP ping status {status!r}"
                    return status == "ok"
        else:
            payload = response.json()
            status = payload.get("result", {}).get("structuredContent", {}).get("status")
            self.last_ping_failure = f"MCP ping status {status!r}"
            return status == "ok"
        self.last_ping_failure = f"MCP response had no JSON-RPC data frame: {response.text[:500]}"
        return False


class ProcessHealthSQLiteTarget(SQLiteTransactionTarget):
    """Fixture transaction target whose MCP health probe uses the real process stack."""

    def __init__(self, root: Path, stack: CurrentDevProcessStack, *, fail_health: bool = False):
        super().__init__(root, fail_health=fail_health)
        self.stack = stack
        self.authenticated_probe_count = 0

    def health_check_under_fence(self):
        self.events.append("health_fenced")
        self.stack.assert_alive()
        mcp_healthy = self.stack.authenticated_ping()
        self.authenticated_probe_count += 1
        if self.fence_lost_after_health:
            self.fenced = False
            self.fence_mode = "normal"
            self.fence_generation += 1
        if self.fence_lost_at_health:
            self.fenced = False
            self.fence_mode = "normal"
            self.fence_generation += 1
        with sqlite3.connect(self.db_path) as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            integrity = db.execute("PRAGMA integrity_check").fetchone()[0]
        database_healthy = version == 5 and integrity == "ok" and not self.fail_health
        return HealthReport(
            database_healthy,
            self.stack.processes["worker"].poll() is None,
            self.stack.processes["supervisor"].poll() is None,
            self.stack.processes["mcp"].poll() is None,
            mcp_healthy,
            True,
            self.fenced is True,
        )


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


def test_current_dev_process_integration_uses_authenticated_mcp_and_temp_sqlite(signed_stage, tmp_path):
    verifier, _, paths, _ = signed_stage
    release = verifier.verify("fixture-001")
    app_root = tmp_path / "current-dev-processes"
    with CurrentDevProcessStack(app_root) as stack:
        process_ids = {process.pid for process in stack.processes.values()}
        assert len(process_ids) == 3
        assert (stack.data_dir / "supervisor.lock").is_file()
        assert (stack.worker_root / "worker.lock").read_text().strip() == str(stack.processes["worker"].pid)
        assert stack.authenticated_ping()

        success_root = app_root / "update-success"
        success_root.mkdir(mode=0o700)
        successful = ProcessHealthSQLiteTarget(success_root, stack)
        success_ledger_root = success_root / "replay"
        success_ledger_root.mkdir(mode=0o700)
        success = UpdateCoordinator(ReplayLedger(success_ledger_root, owner_uid=os.getuid())).apply_to_fake_target(
            release, successful
        )
        assert success.status == "succeeded"
        assert successful.authenticated_probe_count == 1
        assert fake_current_commit(success_root) == COMMIT
        with sqlite3.connect(successful.db_path) as db:
            assert db.execute("PRAGMA user_version").fetchone()[0] == 5
        assert stack.database_path != successful.db_path

        failure_root = app_root / "update-health-failure"
        failure_root.mkdir(mode=0o700)
        failed_health = ProcessHealthSQLiteTarget(failure_root, stack, fail_health=True)
        failure_ledger_root = failure_root / "replay"
        failure_ledger_root.mkdir(mode=0o700)
        rolled_back = UpdateCoordinator(ReplayLedger(failure_ledger_root, owner_uid=os.getuid())).apply_to_fake_target(
            release, failed_health
        )
        assert rolled_back.status == "rolled_back"
        assert failed_health.authenticated_probe_count == 1
        assert failed_health.events.index("restore_backup") < failed_health.events.index("unfence")
        assert fake_current_commit(failure_root) == "b" * 40
        with sqlite3.connect(failed_health.db_path) as db:
            assert db.execute("PRAGMA user_version").fetchone()[0] == 4

        unknown_root = app_root / "update-unknown-fence"
        unknown_root.mkdir(mode=0o700)
        unknown = ProcessHealthSQLiteTarget(unknown_root, stack)
        unknown.fence_lost_after_health = True
        unknown_ledger_root = unknown_root / "replay"
        unknown_ledger_root.mkdir(mode=0o700)
        manual = UpdateCoordinator(ReplayLedger(unknown_ledger_root, owner_uid=os.getuid())).apply_to_fake_target(
            release, unknown
        )
        assert manual.status == "manual_recovery"
        assert unknown.authenticated_probe_count == 1
        assert "restore_backup" not in unknown.events
        assert fake_current_commit(unknown_root) == COMMIT
    # Each subprocess must have exited; SIGTERM is the expected test cleanup path.
    assert all(process.poll() is not None for process in stack.processes.values())


def test_process_maintenance_uses_one_shared_application_database(tmp_path):
    """Exercise drain and fenced fixture DB recovery against the process stack's actual DB."""
    app_root = tmp_path / "shared-db-processes"
    with CurrentDevProcessStack(app_root) as stack:
        read_token = stack.access_token
        assert read_token and stack.authenticated_ping()
        # A normal read-authorized MCP session cannot start an owner operation.
        denied = asyncio.run(stack._rpc_tool_call(read_token, "begin_maintenance", {"timeout_seconds": 2}))
        assert denied.get("error") or denied.get("result", {}).get("isError") is True

        operator_token = asyncio.run(stack._authenticate_and_ping("jarvis.read jarvis.maintenance"))
        with sqlite3.connect(stack.database_path) as db:
            db.execute("CREATE TABLE IF NOT EXISTS p0_candidate_fixture (value TEXT NOT NULL)")
            db.execute("DELETE FROM p0_candidate_fixture")
            db.execute("INSERT INTO p0_candidate_fixture VALUES ('base')")

        def call(token: str, name: str, **arguments):
            payload = asyncio.run(stack._rpc_tool_call(token, name, arguments))
            result = payload.get("result", {})
            assert not result.get("isError"), payload
            return result.get("structuredContent", result)

        def drain() -> int:
            status = call(operator_token, "begin_maintenance", timeout_seconds=5)
            assert status["mode"] == "health_only"
            assert status["active"] == 0 and status["active_tasks_known"] is True
            assert status["accepting_work"] is False
            assert stack.authenticated_ping()
            return status["generation"]

        def backup(path: Path) -> None:
            with sqlite3.connect(stack.database_path) as source, sqlite3.connect(path) as target:
                source.backup(target)

        def restore(path: Path) -> None:
            with sqlite3.connect(path) as source, sqlite3.connect(stack.database_path) as target:
                source.backup(target)

        # Health failure restores the same process DB before its admission gate opens.
        generation = drain()
        snapshot = app_root / "health-failure.sqlite"
        backup(snapshot)
        with sqlite3.connect(stack.database_path) as db:
            db.execute("UPDATE p0_candidate_fixture SET value='candidate-invalid'")
            observed = db.execute("SELECT value FROM p0_candidate_fixture").fetchone()[0]
        health_ok = observed == "candidate-v2"
        assert not health_ok
        restore(snapshot)
        with sqlite3.connect(stack.database_path) as db:
            assert db.execute("SELECT value FROM p0_candidate_fixture").fetchone()[0] == "base"
        resumed = call(operator_token, "resume_maintenance", generation=generation)
        assert resumed["mode"] == "normal" and stack.authenticated_ping()

        # Successful fixture switch and DB reopen use the identical shared DB path.
        generation = drain()
        with sqlite3.connect(stack.database_path) as db:
            db.execute("UPDATE p0_candidate_fixture SET value='candidate-v2'")
            assert db.execute("SELECT value FROM p0_candidate_fixture").fetchone()[0] == "candidate-v2"
            assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        resumed = call(operator_token, "resume_maintenance", generation=generation)
        assert resumed["mode"] == "normal" and stack.authenticated_ping()
        with sqlite3.connect(stack.database_path) as db:
            assert db.execute("SELECT value FROM p0_candidate_fixture").fetchone()[0] == "candidate-v2"

        # A changed external fence after a fixture commit forbids DB restoration.
        generation = drain()
        snapshot = app_root / "lost-fence.sqlite"
        backup(snapshot)
        with sqlite3.connect(stack.database_path) as db:
            db.execute("UPDATE p0_candidate_fixture SET value='candidate-v3'")
        sidecar = app_root / "app-data" / "maintenance.sqlite3"
        with sqlite3.connect(sidecar) as db:
            db.execute("UPDATE maintenance_state SET mode='normal', generation=generation+1 WHERE singleton=1")
        observed = call(read_token, "get_maintenance_status")
        assert observed["mode"] == "normal" and observed["generation"] != generation
        # Manual recovery is required: preserve the post-commit DB as-is.
        with sqlite3.connect(stack.database_path) as db:
            assert db.execute("SELECT value FROM p0_candidate_fixture").fetchone()[0] == "candidate-v3"
        assert snapshot.stat().st_size != 0
        with sqlite3.connect(snapshot) as db:
            assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert all(process.poll() is not None for process in stack.processes.values())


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


@pytest.mark.parametrize("fault", ["unknown", "normal", "active_unknown", "active_nonzero"])
def test_rollback_requires_fresh_held_generation_and_known_zero_active(signed_stage, fault):
    verifier, _, paths, _ = signed_stage
    release = verifier.verify("fixture-001")
    target_root = paths.approval_state_root.parent / f"fence-evidence-{fault}"
    target_root.mkdir(mode=0o700)
    target = FixtureTarget(target_root, fail_health=True)
    target.snapshot_fault_at = 3
    target.snapshot_fault = fault
    result = UpdateCoordinator(ReplayLedger(paths.approval_state_root, owner_uid=os.getuid())).apply_to_fake_target(
        release, target
    )
    assert result.status == "manual_recovery"
    assert "restore_release" not in target.events
    assert "restore_backup" not in target.events
    assert fake_current_commit(target_root) == COMMIT


@pytest.mark.parametrize("fence_response", [False, None])
def test_rollback_requires_positive_fence_response(signed_stage, fence_response):
    verifier, _, paths, _ = signed_stage
    release = verifier.verify("fixture-001")
    target_root = paths.approval_state_root.parent / f"fence-response-{fence_response}"
    target_root.mkdir(mode=0o700)
    target = SQLiteTransactionTarget(target_root, fail_health=True)
    target.override_fence_state_response = True
    target.fence_state_response = fence_response
    ledger_root = target_root / "replay"
    ledger_root.mkdir(mode=0o700)
    result = UpdateCoordinator(ReplayLedger(ledger_root, owner_uid=os.getuid())).apply_to_fake_target(release, target)
    assert result.status == "manual_recovery"
    assert "restore_release" not in target.events
    assert "restore_backup" not in target.events
    with sqlite3.connect(target.db_path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 5


def test_rollback_rechecks_generation_before_restoring_database(signed_stage):
    verifier, _, paths, _ = signed_stage
    release = verifier.verify("fixture-001")
    target_root = paths.approval_state_root.parent / "fence-lost-during-rollback"
    target_root.mkdir(mode=0o700)
    target = SQLiteTransactionTarget(target_root, fail_health=True)
    target.lose_fence_after_release_restore = True
    ledger_root = target_root / "replay"
    ledger_root.mkdir(mode=0o700)
    result = UpdateCoordinator(ReplayLedger(ledger_root, owner_uid=os.getuid())).apply_to_fake_target(release, target)
    assert result.status == "manual_recovery"
    assert target.events.count("restore_release") == 1
    assert "restore_backup" not in target.events
    with sqlite3.connect(target.db_path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 5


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


def _terminal_outcome(update_id="update-test-0001", *, status="succeeded", rollback="not_needed"):
    return TerminalOutcome.from_mapping(
        {
            "schema_version": 1,
            "update_id": update_id,
            "commit": COMMIT,
            "status": status,
            "timestamps": {
                "started_at": "2026-12-04T12:00:00.000000Z",
                "completed_at": "2026-12-04T12:03:00.000000Z",
            },
            "health": {"database": True, "api": True, "mcp": True, "supervisor": True, "worker": True},
            "rollback": rollback,
        }
    )


class FixtureMaintenanceAdmission:
    def __init__(self, mode="normal"):
        self.mode = mode
        self.active_event_imports = 0

    @contextmanager
    def admission(self):
        if self.mode != "normal":
            raise RuntimeError("maintenance fence blocks event import")
        self.active_event_imports += 1
        try:
            yield
        finally:
            self.active_event_imports -= 1


class FixtureUpdateEventService:
    """SQLite-backed import fixture; dispatch remains separately fenced."""

    def __init__(self, path: Path, *, crash_after_first_commit=False):
        self.path = path
        self.crash_after_first_commit = crash_after_first_commit
        self.crash_pending = crash_after_first_commit
        self.dispatches = 0
        with sqlite3.connect(self.path) as db:
            db.executescript(
                "CREATE TABLE event_occurrences (event_id TEXT PRIMARY KEY, name TEXT NOT NULL, "
                "occurred_at TEXT NOT NULL, data_json TEXT NOT NULL);"
                "CREATE TABLE subscriptions (id TEXT PRIMARY KEY, active INTEGER NOT NULL, "
                "authorized INTEGER NOT NULL);"
                "CREATE TABLE webhook_deliveries (event_id TEXT NOT NULL, subscription_id TEXT NOT NULL, "
                "PRIMARY KEY(event_id, subscription_id));"
                "INSERT INTO subscriptions VALUES('active-authorized',1,1);"
                "INSERT INTO subscriptions VALUES('inactive-authorized',0,1);"
                "INSERT INTO subscriptions VALUES('active-unauthorized',1,0);"
            )

    def import_update_event(self, *, event_id, name, data, occurred_at):
        with sqlite3.connect(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                "SELECT name,occurred_at,data_json FROM event_occurrences WHERE event_id=?", (event_id,)
            ).fetchone()
            data_json = canonical(data).decode()
            if existing is not None:
                if existing != (name, occurred_at, data_json):
                    raise AssertionError("stable event id was reused with different payload")
                return False
            db.execute("INSERT INTO event_occurrences VALUES(?,?,?,?)", (event_id, name, occurred_at, data_json))
            db.execute(
                "INSERT INTO webhook_deliveries SELECT ?,id FROM subscriptions WHERE active=1 AND authorized=1",
                (event_id,),
            )
            db.commit()
        if self.crash_pending:
            self.crash_pending = False
            raise RuntimeError("simulated crash after durable event import")
        return True

    def dispatch_once(self, maintenance):
        # Dispatch is a separate effect and cannot run while health-only/draining.
        with maintenance.admission():
            self.dispatches += 1


def test_terminal_outbox_crash_restart_duplicate_is_stable_and_authorized(tmp_path):
    outbox_root = tmp_path / "update-outbox"
    outbox_root.mkdir(mode=0o700)
    outbox = DurableOutcomeOutbox(outbox_root, owner_uid=os.getuid())
    outcome = _terminal_outcome(status="rolled_back", rollback="completed")
    outbox.record(outcome)

    event_db = tmp_path / "mcp-events.sqlite"
    service = FixtureUpdateEventService(event_db, crash_after_first_commit=True)
    maintenance = FixtureMaintenanceAdmission()
    # The first MCP process exits after the outbox record exists but before its
    # event import has been acknowledged. Its DB transaction commits and then
    # the fixture injects a crash to exercise the uncertain-ack retry path.
    bridge = UpdateEventBridge(DurableOutcomeOutbox(outbox_root, owner_uid=os.getuid()))
    with pytest.raises(RuntimeError, match="simulated crash"):
        bridge.import_pending(service, maintenance)
    stable_id = stable_update_event_id(outcome.update_id)
    assert maintenance.active_event_imports == 0

    # A fresh bridge instance models MCP restart: the durable terminal record is
    # reread and the exact same event id makes the second import idempotent.
    restarted_bridge = UpdateEventBridge(DurableOutcomeOutbox(outbox_root, owner_uid=os.getuid()))
    assert restarted_bridge.import_pending(service, maintenance) == [stable_id]
    assert restarted_bridge.import_pending(service, maintenance) == [stable_id]
    with sqlite3.connect(event_db) as db:
        occurrences = db.execute("SELECT event_id,name,data_json FROM event_occurrences").fetchall()
        deliveries = db.execute("SELECT subscription_id FROM webhook_deliveries").fetchall()
    assert len(occurrences) == 1
    assert occurrences[0][0] == stable_id
    assert occurrences[0][1] == OUTCOME_EVENT_NAME
    payload = json.loads(occurrences[0][2])
    assert set(payload) == {"update_id", "commit", "status", "timestamps", "health", "rollback"}
    assert payload["status"] == "rolled_back" and payload["rollback"] == "completed"
    assert deliveries == [("active-authorized",)]
    assert service.dispatches == 0

    # If application DB rollback removes an already-imported occurrence, the
    # durable external outcome replays the same ID once into the restored DB.
    restored_db = tmp_path / "mcp-events-restored.sqlite"
    restored_service = FixtureUpdateEventService(restored_db)
    assert UpdateEventBridge(outbox).import_pending(restored_service, maintenance) == [stable_id]
    with sqlite3.connect(restored_db) as db:
        assert db.execute("SELECT COUNT(*) FROM event_occurrences").fetchone()[0] == 1
        assert db.execute("SELECT event_id FROM event_occurrences").fetchone()[0] == stable_id


def test_terminal_outbox_never_imports_or_dispatches_under_fence(tmp_path):
    outbox_root = tmp_path / "update-outbox"
    outbox_root.mkdir(mode=0o700)
    outbox = DurableOutcomeOutbox(outbox_root, owner_uid=os.getuid())
    outbox.record(_terminal_outcome())
    service = FixtureUpdateEventService(tmp_path / "mcp-events.sqlite")
    maintenance = FixtureMaintenanceAdmission(mode="health_only")

    with pytest.raises(RuntimeError, match="maintenance fence"):
        UpdateEventBridge(outbox).import_pending(service, maintenance)
    with pytest.raises(RuntimeError, match="maintenance fence"):
        service.dispatch_once(maintenance)
    with sqlite3.connect(service.path) as db:
        assert db.execute("SELECT COUNT(*) FROM event_occurrences").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM webhook_deliveries").fetchone()[0] == 0
    assert service.dispatches == 0


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda item: item.update(secret="must-not-leak"), "unknown fields"),
        (lambda item: item["health"].update(password=True), "unknown fields"),
        (lambda item: item["timestamps"].update(completed_at="not-a-date"), "UTC timestamp"),
        (lambda item: item["health"].update(mcp=1), "must be booleans"),
        (lambda item: item.update(status="pending"), "not terminal"),
        (lambda item: item.update(status={"secret": "ignored"}), "not terminal"),
        (lambda item: item.update(rollback=["not_needed"]), "rollback status is invalid"),
        (lambda item: item.update(rollback="completed"), "conflicts"),
    ],
)
def test_terminal_outcome_schema_fails_closed(mutate, message):
    item = _terminal_outcome().as_mapping()
    mutate(item)
    with pytest.raises(BridgeVerificationError, match=message):
        validate_outcome(item)


def test_terminal_outbox_rejects_symlink_and_conflicting_update_id(tmp_path):
    outbox_root = tmp_path / "update-outbox"
    outbox_root.mkdir(mode=0o700)
    outbox = DurableOutcomeOutbox(outbox_root, owner_uid=os.getuid())
    outcome = _terminal_outcome()
    outbox.record(outcome)
    with pytest.raises(BridgeVerificationError, match="different terminal record"):
        outbox.record(_terminal_outcome(status="manual_recovery", rollback="not_attempted"))

    symlink_root = tmp_path / "symlink-outbox"
    symlink_root.mkdir(mode=0o700)
    target = tmp_path / "outside.json"
    target.write_text(json.dumps(outcome.as_mapping()))
    (symlink_root / f"{outcome.update_id}.json").symlink_to(target)
    symlink_outbox = DurableOutcomeOutbox(symlink_root, owner_uid=os.getuid())
    with pytest.raises(BridgeVerificationError, match="non-symlink"):
        symlink_outbox.read(outcome.update_id)
