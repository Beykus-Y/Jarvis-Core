"""Disposable end-to-end updater acceptance using one exact Actions artifact.

Run explicitly with JARVIS_ACCEPTANCE_ACTIONS_JSON and
JARVIS_ACCEPTANCE_BUNDLE set. The JSON must be saved from the read-only GitHub
connector's exact run+jobs response. This test never calls GitHub or production.
Its ephemeral signing key is test-only and does not represent owner approval.
"""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import os
import runpy
import shutil
import signal
import sqlite3
import stat
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx2
import pytest
from acceptance_support import ConnectorSnapshotClient
from conftest import TEST_SECRET, subscribe_event, wait_for
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import jarvis_core.update_events as update_events_module
from jarvis_core.events import UPDATE_TERMINAL
from jarvis_core.update_events import stable_update_event_id

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from deploy.updater import apply_adapter as apply  # noqa: E402
from deploy.updater.update_event_bridge import DurableOutcomeOutbox  # noqa: E402
from deploy.updater.update_runner import (  # noqa: E402
    APPROVAL_NAME,
    APPROVAL_SIGNATURE_NAME,
    MANIFEST_NAME,
    MANIFEST_SIGNATURE_NAME,
    ReleaseVerifier,
    ReplayLedger,
    RunnerPaths,
)

TARGET_SHA = os.environ.get("JARVIS_ACCEPTANCE_SHA", "")
TARGET_RUN_ID = int(os.environ.get("JARVIS_ACCEPTANCE_RUN_ID", "0"))
TARGET_ATTEMPT = int(os.environ.get("JARVIS_ACCEPTANCE_ATTEMPT", "0"))
TARGET_BUNDLE_SHA256 = os.environ.get("JARVIS_ACCEPTANCE_BUNDLE_SHA256", "")
REQUIRED_JOBS = {"test (3.10)", "test (3.12)", "package-candidate", "bundle-install-acceptance"}

_PROCESS_FIXTURES = runpy.run_path(str(Path(__file__).with_name("test_update_runner.py")))
CurrentDevProcessStack = _PROCESS_FIXTURES["CurrentDevProcessStack"]


class FixtureMaintenanceTokenFactory:
    SCOPES = ("jarvis.read", "jarvis.maintenance")

    def __init__(self, stack):
        self.stack = stack
        self.token = None

    def prime(self):
        self.token = asyncio.run(self.stack._authenticate_and_ping(" ".join(self.SCOPES)))

    def get_access_token(self, *, scopes):
        assert scopes == self.SCOPES and self.token is not None
        return self.token


def _canonical(value: dict) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def _make_signed_stage(root: Path, bundle: Path, ci: ConnectorSnapshotClient, scenario: str):
    stage_root = root / "stage"
    release_root = stage_root / f"actual_{scenario}"
    key_dir = root / "trusted-key"
    state_root = root / "replay-ledger"
    outbox = root / "updater-outbox"
    for directory in (stage_root, release_root, key_dir, state_root, outbox):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory.chmod(0o700)

    private_key = Ed25519PrivateKey.generate()
    public_key = private_key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    pinned = key_dir / "owner-ed25519.pub"
    pinned.write_bytes(public_key)
    pinned.chmod(0o400)
    artifact_name = f"jarvis-core-offline-{TARGET_SHA}.tar.zst"
    artifact_hash = hashlib.sha256(bundle.read_bytes()).hexdigest()
    manifest = {
        "schema_version": 1,
        "repository": "Beykus-Y/Jarvis-Core",
        "commit": TARGET_SHA,
        "artifact": {"id": artifact_name, "sha256": artifact_hash},
        "attestations": {
            "ci": {"run_id": TARGET_RUN_ID, "conclusion": "success"},
            "schema_migration": {"from": "v4-fixture", "to": "v5-fixture", "fixture_result": "passed"},
            "backup_rollback_plan": "Disposable SQLite fixture only; restore sealed backup before resume.",
        },
    }
    manifest_bytes = _canonical(manifest)
    approval_id = f"fixture_{scenario}_accept_0001"
    now = datetime.now(timezone.utc).replace(microsecond=0)
    approval = {
        "schema_version": 1,
        "approval_id": approval_id,
        "repository": "Beykus-Y/Jarvis-Core",
        "commit": TARGET_SHA,
        "artifact_sha256": artifact_hash,
        "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
        "issued_at": now.isoformat().replace("+00:00", "Z"),
        "expires_at": (now + timedelta(minutes=30)).isoformat().replace("+00:00", "Z"),
        "run_attempt": TARGET_ATTEMPT,
    }
    approval_bytes = _canonical(approval)
    files = {
        MANIFEST_NAME: manifest_bytes,
        MANIFEST_SIGNATURE_NAME: private_key.sign(manifest_bytes),
        APPROVAL_NAME: approval_bytes,
        APPROVAL_SIGNATURE_NAME: private_key.sign(approval_bytes),
    }
    for name, data in files.items():
        file = release_root / name
        file.write_bytes(data)
        file.chmod(0o400)
    shutil.copyfile(bundle, release_root / artifact_name)
    (release_root / artifact_name).chmod(0o400)
    release_root.chmod(0o500)

    paths = RunnerPaths(stage_root, pinned, os.getuid(), os.getuid(), state_root, outbox, root / "unused-token")
    return ReleaseVerifier(paths, ci_client=ci), paths, f"actual_{scenario}", outbox


class ActualCandidateTarget:
    """Real filesystem updater + process-backed MCP fence, all under tmp_path."""

    def __init__(self, root: Path, stack, token_source, outbox_root: Path, *, fail_candidate_health: bool):
        self.root = root
        self.stack = stack
        self.control = apply.FixedLocalMaintenanceControl(token_source)
        self.outbox = DurableOutcomeOutbox(outbox_root, owner_uid=os.getuid())
        self.fail_candidate_health = fail_candidate_health
        self.current_health_attempt = 0
        self.progress: list[tuple] = []
        self.calls: list[str] = []
        self.restart_stage = "not-started"
        for name in ("releases", "state", "config", "backups", "journal", "disposable"):
            (root / name).mkdir(mode=0o700, parents=True, exist_ok=True)
        self.previous_commit = "b" * 40
        (root / "releases" / self.previous_commit).mkdir(mode=0o700)
        self.paths = apply.TargetPaths(
            release_root=root / "releases",
            current_link=root / "current",
            database=stack.database_path,
            encryption_key=root / "state" / "secrets.key",
            service_config=root / "config" / "jarvis.env",
            backup_root=root / "backups",
            journal_root=root / "journal",
            terminal_outbox=root / "updater-outbox",
            disposable_root=root / "disposable",
        )
        self.paths.current_link.symlink_to(f"releases/{self.previous_commit}")
        self.paths.encryption_key.write_bytes(b"temporary test key material only")
        self.paths.encryption_key.chmod(0o600)
        self.paths.service_config.write_bytes(b"temporary fixture config only\n")
        self.paths.service_config.chmod(0o600)
        with sqlite3.connect(self.paths.database) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS updater_acceptance_fixture (singleton INTEGER PRIMARY KEY, active_commit TEXT NOT NULL)"
            )
            db.execute("INSERT OR REPLACE INTO updater_acceptance_fixture VALUES (1, ?)", (self.previous_commit,))
        self.filesystem = apply.FixedTargetFilesystem(self.paths, owner_uid=os.getuid())
        self.lock_path = root / "apply.lock"
        self.lock_path.touch(mode=0o600)

    @contextmanager
    def apply_lock(self):
        with self.lock_path.open("r+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def preflight(self):
        self.calls.append("preflight")
        assert self.root.is_absolute() and self.root.is_dir()
        self.stack.assert_alive()

    def initial_release(self):
        self.calls.append("initial_release")
        return self.filesystem.current_commit()

    def status(self):
        self.calls.append("status")
        return self.control.status()

    def begin_drain(self, timeout_seconds):
        self.calls.append("begin_drain")
        return self.control.begin(timeout_seconds=timeout_seconds)

    def record_progress(self, release, phase, generation, backup_id):
        self.progress.append((release.commit, phase, generation, backup_id))

    def stop_services(self):
        self.calls.append("stop_services")
        # This is a real stop/start of the disposable MCP/supervisor/worker
        # processes. It never invokes systemd or controls a host service.
        old_args = {name: list(self.stack.processes[name].args) for name in ("worker", "supervisor", "mcp")}
        for name in ("worker", "supervisor", "mcp"):
            process = self.stack.processes[name]
            if process.poll() is None:
                process.send_signal(signal.SIGTERM)
                process.wait(timeout=10)
        self._restart_args = old_args

    def backup(self, update_id):
        self.calls.append("backup")
        return self.filesystem.backup(update_id)

    def install(self, release):
        self.calls.append("install")
        return self.filesystem.install(release)

    def switch(self, commit):
        self.calls.append("switch")
        self.filesystem.switch(commit)
        with sqlite3.connect(self.paths.database) as db:
            db.execute("UPDATE updater_acceptance_fixture SET active_commit=? WHERE singleton=1", (commit,))

    def start_services(self):
        self.calls.append("start_services")
        self.restart_stage = "mcp-launch"
        self.stack._start_process("mcp", self._restart_args["mcp"])
        self.restart_stage = "mcp-ready"
        # The shared helper asserts every process, including the intentionally
        # stopped supervisor/worker. Wait for MCP alone before restarting them.
        deadline = time.monotonic() + 15
        while not self.stack._tcp_ready() and time.monotonic() < deadline:
            process = self.stack.processes["mcp"]
            if process.poll() is not None:
                raise AssertionError("restarted fixture MCP exited before readiness")
            time.sleep(0.025)
        if not self.stack._tcp_ready():
            raise AssertionError("timed out waiting for restarted fixture MCP")
        self.restart_stage = "supervisor-launch"
        self.stack._start_process("supervisor", self._restart_args["supervisor"])
        self.restart_stage = "worker-launch"
        self.stack._start_process("worker", self._restart_args["worker"])
        self.restart_stage = "supervisor-worker-ready"
        self.stack._wait_for(
            lambda: (self.stack.data_dir / "supervisor.lock").is_file()
            and (self.stack.worker_root / "worker.lock").is_file(),
            timeout=15,
            label="restarted fixture supervisor and worker",
        )
        self.restart_stage = "all-ready"
        self.stack.assert_alive()

    def health(self, generation):
        self.calls.append("health")
        self.stack.assert_alive()
        api, mcp = self.control.authenticated_health()
        state = self.control.status()
        with sqlite3.connect(self.paths.database) as db:
            db_ok = db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            active = db.execute("SELECT active_commit FROM updater_acceptance_fixture WHERE singleton=1").fetchone()[0]
        current = self.filesystem.current_commit()
        self.current_health_attempt += 1
        if self.fail_candidate_health and current != self.previous_commit and self.current_health_attempt == 1:
            api = False
        held = (
            state.mode == "health_only"
            and state.generation == generation
            and state.active_tasks_known
            and state.active == 0
            and state.accepting_work is False
        )
        return apply.ApplyHealth(
            database=db_ok and active == current,
            api=api,
            mcp=mcp,
            supervisor=self.stack.processes["supervisor"].poll() is None,
            worker=self.stack.processes["worker"].poll() is None,
            fence_held=held,
        )

    def restore(self, previous_commit, backup):
        self.calls.append("restore")
        self.filesystem.switch(previous_commit)
        self.filesystem.restore(backup)

    def resume(self, generation):
        self.calls.append("resume")
        return self.control.resume(generation=generation)

    def record_outcome(self, outcome):
        self.calls.append("record_outcome")
        record = self.outbox.record(outcome)
        # The test runner is deliberately unprivileged. The group fixture below
        # validates the production 0440 record mode against synthetic identities.
        record.chmod(0o440)


def _install_disposable_control_group_reader(monkeypatch, outbox_root: Path) -> None:
    """Check fixed reader-group semantics without modifying host accounts."""
    import jarvis_core.update_events as update_events_module

    reader_gid = 4200
    worker_gid = 4300
    runtime_uid = 1200
    outbox_root.parent.mkdir(parents=True, exist_ok=True)
    outbox_root.mkdir(mode=0o750, parents=True, exist_ok=True)
    outbox_root.chmod(0o750)
    directory_check = update_events_module._directory_accessible_by_runtime
    file_check = update_events_module._file_accessible_by_runtime

    def trusted_parent(info):
        return (
            info.st_uid == os.getuid()
            and stat.S_ISDIR(info.st_mode)
            and not info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
        )

    def directory_reader(info):
        assert info.st_uid == os.getuid() and info.st_gid == os.getgid()
        assert stat.S_IMODE(info.st_mode) == 0o750
        simulated = SimpleNamespace(st_mode=stat.S_IFDIR | 0o750, st_uid=0, st_gid=reader_gid)
        assert directory_check(simulated, euid=runtime_uid, groups={reader_gid})
        assert not directory_check(simulated, euid=runtime_uid + 1, groups={worker_gid})
        return True

    def file_reader(info):
        assert info.st_uid == os.getuid() and info.st_gid == os.getgid()
        assert stat.S_IMODE(info.st_mode) == 0o440 and info.st_nlink == 1
        simulated = SimpleNamespace(st_mode=stat.S_IFREG | 0o440, st_uid=0, st_gid=reader_gid, st_nlink=1)
        assert file_check(simulated, euid=runtime_uid, groups={reader_gid})
        assert not file_check(simulated, euid=runtime_uid + 1, groups={worker_gid})
        return True

    monkeypatch.setattr(update_events_module, "_parent_directory_trusted", trusted_parent)
    monkeypatch.setattr(update_events_module, "_directory_accessible_by_runtime", directory_reader)
    monkeypatch.setattr(update_events_module, "_file_accessible_by_runtime", file_reader)


@pytest.mark.skipif(
    not all(
        os.environ.get(name)
        for name in (
            "JARVIS_ACCEPTANCE_ACTIONS_JSON",
            "JARVIS_ACCEPTANCE_BUNDLE",
            "JARVIS_ACCEPTANCE_SHA",
            "JARVIS_ACCEPTANCE_RUN_ID",
            "JARVIS_ACCEPTANCE_ATTEMPT",
            "JARVIS_ACCEPTANCE_BUNDLE_SHA256",
        )
    ),
    reason="set exact live Actions snapshot, SHA, run, attempt, digest, and official bundle paths",
)
def test_actual_official_candidate_success_and_rollback_emit_native_terminal(
    settings, server_factory, callback_receiver, tmp_path, monkeypatch
):
    actions_json = Path(os.environ["JARVIS_ACCEPTANCE_ACTIONS_JSON"]).resolve(strict=True)
    bundle = Path(os.environ["JARVIS_ACCEPTANCE_BUNDLE"]).resolve(strict=True)
    assert hashlib.sha256(bundle.read_bytes()).hexdigest() == TARGET_BUNDLE_SHA256
    ci = ConnectorSnapshotClient(actions_json, expected_sha=TARGET_SHA)
    # Synthetic numeric identities preserve and exercise the root:control
    # group allow/deny contract; no host user or group is changed.
    _install_disposable_control_group_reader(monkeypatch, update_events_module.UPDATE_OUTBOX_ROOT)
    server = server_factory(settings)
    runtime = server.application.runtime

    async def subscribe():
        async with httpx2.AsyncClient() as http:
            response = await subscribe_event(
                http,
                server.url,
                callback_receiver.url,
                name="update.terminal",
                arguments={},
                secret=TEST_SECRET,
            )
            assert response.status_code == 200, response.text

    asyncio.run(subscribe())

    async def import_on_runtime_loop():
        worker = runtime.events._worker
        loop = worker.get_loop() if worker is not None else runtime.events._wake._loop
        assert loop is not None
        future = asyncio.run_coroutine_threadsafe(runtime.import_update_outbox(), loop)
        return await asyncio.wrap_future(future)

    for scenario, force_failure in (("success", False), ("rollback", True)):
        work = tmp_path / scenario
        work.mkdir(mode=0o700)
        verifier, paths, stage_id, _stage_outbox_root = _make_signed_stage(work / "signed", bundle, ci, scenario)
        with CurrentDevProcessStack(work / "process-stack") as stack:
            monkeypatch.setattr(apply, "MCP_PORT", stack.port)
            token_source = FixtureMaintenanceTokenFactory(stack)
            token_source.prime()
            target = ActualCandidateTarget(
                work / "target",
                stack,
                token_source,
                update_events_module.UPDATE_OUTBOX_ROOT,
                fail_candidate_health=force_failure,
            )
            adapter = apply.ApplyAdapter(
                verifier,
                ReplayLedger(paths.approval_state_root, owner_uid=os.getuid()),
                target,
                enabled=True,
                disposable_target_confirmed=True,
            )
            result = adapter.apply(stage_id)
            expected = "rolled_back" if force_failure else "succeeded"
            assert result.status == expected, {
                "status": result.status,
                "reason": result.reason,
                "calls_tail": target.calls[-8:],
                "phase_tail": [phase for _commit, phase, _generation, _backup in target.progress[-4:]],
                "restart_stage": target.restart_stage,
            }
            assert target.filesystem.current_commit() == ("b" * 40 if force_failure else TARGET_SHA)
            assert target.control.status().mode == "normal"
            if force_failure:
                with sqlite3.connect(target.paths.database) as db:
                    assert (
                        db.execute("SELECT active_commit FROM updater_acceptance_fixture WHERE singleton=1").fetchone()[
                            0
                        ]
                        == "b" * 40
                    )
        # The runtime imports the terminal record produced by that same ApplyAdapter
        # invocation through its native fixed-outbox reader and event catalog.
        imported = asyncio.run(import_on_runtime_loop())
        assert imported == 1
        expected_id = stable_update_event_id(f"fixture_{scenario}_accept_0001")
        occurrence = runtime.db.fetchone(
            "SELECT name, data_json FROM event_occurrences WHERE event_id=?", (expected_id,)
        )
        assert occurrence is not None and occurrence[0] == UPDATE_TERMINAL.name
        payload = json.loads(occurrence[1])
        assert payload["status"] == ("rolled_back" if force_failure else "succeeded")
        assert payload["rollback"] == ("completed" if force_failure else "not_needed")
        delivered = asyncio.run(
            wait_for(
                lambda scenario=scenario: next(
                    (
                        item
                        for item in callback_receiver.events
                        if item["payload"].get("data", {}).get("update_id") == f"fixture_{scenario}_accept_0001"
                    ),
                    None,
                )
            )
        )
        assert delivered["signature_valid"] is True
