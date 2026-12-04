"""Disposable GitHub-hosted systemd fixture for the updater apply adapter.

This file is intentionally not an operator CLI. It refuses to run outside a
GitHub-hosted Actions VM, as root, and with an active system manager. It creates
three uniquely named synthetic services, a loopback-only authenticated MCP
fixture, temporary release/SQLite/key/config paths, and an ephemeral signing
key. It never addresses the production unit names or filesystem paths.
"""

from __future__ import annotations

import base64
import fcntl
import grp
import hashlib
import http.client
import io
import json
import os
import pwd
import secrets
import shutil
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import venv
import zipfile
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from deploy.updater.apply_adapter import ApplyAdapter, ApplyHealth, FixedTargetFilesystem, MaintenanceState, TargetPaths
from deploy.updater.update_event_bridge import DurableOutcomeOutbox, TerminalOutcome
from deploy.updater.update_runner import (
    APPROVAL_NAME,
    APPROVAL_SIGNATURE_NAME,
    MANIFEST_NAME,
    MANIFEST_SIGNATURE_NAME,
    CIJob,
    CIRun,
    ReleaseVerifier,
    ReplayLedger,
    RunnerPaths,
    VerifiedRelease,
    _validate_manifest,
)

SYSTEMCTL = "/usr/bin/systemctl"
JOURNALCTL = "/usr/bin/journalctl"
GROUPADD = "/usr/sbin/groupadd"
GROUPDEL = "/usr/sbin/groupdel"
REQUIRED_JOBS = ("test (3.10)", "test (3.12)", "package-candidate")
HEALTH_TIMEOUT_SECONDS = 20
UNIT_START_TIMEOUT_SECONDS = 30
UNIT_SHOW_PROPERTIES = "LoadState,ActiveState,SubState,Result,ExecMainCode,ExecMainStatus,MainPID"
_OWNED_FIXTURE_UNITS: set[str] = set()
SYSTEMD_MANAGER_STATE = "unknown"
SYSTEMD_MANAGER_VERSION = "unknown"


def _validate_systemd_readiness(
    pid1_comm: str,
    pid1_executable: str,
    manager_state: str,
    manager_api_available: bool,
) -> None:
    if pid1_comm != "systemd" or pid1_executable != "systemd":
        raise RuntimeError("GitHub-hosted VM PID 1 is not systemd; no fixture was installed")
    if manager_state not in {"running", "degraded", "starting"} or not manager_api_available:
        safe_state = manager_state if manager_state in {"offline", "maintenance", "stopping", "starting"} else "unknown"
        raise RuntimeError(f"GitHub-hosted systemd manager is unavailable (state={safe_state})")


def _systemd_properties(raw: str) -> dict[str, str]:
    properties: dict[str, str] = {}
    for line in raw.splitlines():
        key, separator, value = line.partition("=")
        if separator:
            properties[key] = value
    return properties


def _fixture_unit_state_is_healthy(properties: dict[str, str]) -> bool:
    try:
        main_pid = int(properties.get("MainPID", "0"))
    except ValueError:
        return False
    return (
        properties.get("LoadState") == "loaded"
        and properties.get("ActiveState") == "active"
        and properties.get("SubState") == "running"
        and properties.get("Result") == "success"
        and properties.get("ExecMainCode") == "0"
        and properties.get("ExecMainStatus") == "0"
        and main_pid > 0
    )


def _has_package_candidate_job(workflow_text: str) -> bool:
    in_jobs = False
    for line in workflow_text.splitlines():
        if line == "jobs:":
            in_jobs = True
            continue
        if in_jobs and line and not line.startswith(" "):
            break
        if in_jobs and line == "  package-candidate:":
            return True
    return False


def _validate_systemctl_argv(argv: list[str], owned_units: set[str]) -> None:
    if not argv or argv[0] != SYSTEMCTL:
        raise RuntimeError("fixture refused a non-systemctl command")
    if argv == [SYSTEMCTL, "is-system-running"] or argv == [SYSTEMCTL, "daemon-reload"]:
        return
    if argv == [SYSTEMCTL, "show", "--property=Version", "--value"]:
        return
    if (
        len(argv) == 4
        and argv[:3] == [SYSTEMCTL, "show", f"--property={UNIT_SHOW_PROPERTIES}"]
        and argv[3] in owned_units
    ):
        return
    if len(argv) == 3 and argv[1] in {"start", "stop", "is-active", "reset-failed"} and argv[2] in owned_units:
        return
    if len(argv) == 4 and argv[1:3] == ["kill", "--signal=SIGKILL"] and argv[3] in owned_units:
        return
    raise RuntimeError("fixture refused a systemctl operation outside its manager checks and unique units")


def _command(argv: list[str], *, timeout: int = 30, check: bool = True) -> subprocess.CompletedProcess[str]:
    _validate_systemctl_argv(argv, _OWNED_FIXTURE_UNITS)
    result = subprocess.run(
        argv,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        close_fds=True,
    )
    if check and result.returncode:
        raise RuntimeError(f"fixed fixture systemctl operation failed: {argv[1]}")
    return result


def _require_isolated_runner() -> str:
    global SYSTEMD_MANAGER_STATE
    global SYSTEMD_MANAGER_VERSION
    if os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
        raise RuntimeError("systemd fixture only runs on a GitHub-hosted Actions VM")
    if os.geteuid() != 0:
        raise RuntimeError("systemd fixture requires root only inside its disposable hosted VM")
    checkout_root = _require_checkout_working_directory()
    workspace = os.environ.get("GITHUB_WORKSPACE", "")
    if not workspace or Path(workspace).resolve() != checkout_root:
        raise RuntimeError("fixture checkout root does not match the fixed GitHub workspace")
    if not Path("/run/systemd/system").is_dir() or not Path(SYSTEMCTL).is_file():
        raise RuntimeError("GitHub-hosted VM has no systemd manager; no fixture was installed")
    try:
        pid1_comm = Path("/proc/1/comm").read_text(encoding="ascii").strip()
        pid1_executable = Path("/proc/1/exe").resolve(strict=True).name
    except OSError as exc:
        raise RuntimeError("GitHub-hosted VM PID 1 identity could not be verified") from exc

    state_result = _command([SYSTEMCTL, "is-system-running"], timeout=10, check=False)
    manager_state = state_result.stdout.strip()
    manager_probe = _command([SYSTEMCTL, "show", "--property=Version", "--value"], timeout=10, check=False)
    _validate_systemd_readiness(
        pid1_comm,
        pid1_executable,
        manager_state,
        manager_probe.returncode == 0 and bool(manager_probe.stdout.strip()),
    )
    SYSTEMD_MANAGER_STATE = manager_state
    SYSTEMD_MANAGER_VERSION = manager_probe.stdout.strip()[:128]
    owner_name = os.environ.get("SUDO_USER", "")
    try:
        owner = pwd.getpwnam(owner_name)
    except KeyError as exc:
        raise RuntimeError("fixture has no verified non-root Actions user") from exc
    if owner.pw_uid == 0:
        raise RuntimeError("fixture service user must be unprivileged")
    return owner.pw_name


def _require_checkout_working_directory() -> Path:
    source = Path(__file__).resolve(strict=True)
    checkout_root = source.parents[2]
    expected_source = checkout_root / "deploy" / "updater" / "systemd_fixture.py"
    try:
        working_directory = Path.cwd().resolve(strict=True)
    except OSError as exc:
        raise RuntimeError("fixture working directory could not be verified") from exc
    if source != expected_source or working_directory != checkout_root:
        raise RuntimeError("fixture must run from its fixed test-only Git checkout root")
    return checkout_root


def _fixture_diagnostics(units: dict[str, str], root: Path, token: str) -> dict[str, dict[str, Any]]:
    """Read state and bounded logs only for this run's randomly named units."""
    diagnostics: dict[str, dict[str, Any]] = {}
    for role, unit in units.items():
        if unit not in _OWNED_FIXTURE_UNITS:
            raise RuntimeError("fixture diagnostics refused a unit it does not own")
        state = _command(
            [SYSTEMCTL, "show", f"--property={UNIT_SHOW_PROPERTIES}", unit],
            timeout=10,
            check=False,
        ).stdout.strip()
        logs = ""
        if Path(JOURNALCTL).is_file():
            result = subprocess.run(
                [JOURNALCTL, "--no-pager", "--output=cat", "--lines=20", "--unit", f"{unit}.service"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
                close_fds=True,
            )
            logs = result.stdout
        safe_logs = logs.replace(token, "[REDACTED]").replace(str(root), "<FIXTURE_ROOT>")
        safe_logs = "\n".join(line[:300] for line in safe_logs.splitlines()[-20:])[:4000]
        diagnostics[role] = {"unit": unit, "state": state[:1200], "recent_fixture_logs": safe_logs}
    return diagnostics


def _fixture_unit_states(units: dict[str, str]) -> dict[str, dict[str, str]]:
    states: dict[str, dict[str, str]] = {}
    for role, unit in units.items():
        if unit not in _OWNED_FIXTURE_UNITS:
            raise RuntimeError("fixture state query refused a unit it does not own")
        result = _command(
            [SYSTEMCTL, "show", f"--property={UNIT_SHOW_PROPERTIES}", unit],
            timeout=10,
            check=False,
        )
        properties = _systemd_properties(result.stdout)
        states[role] = properties
    return states


def _unhealthy_fixture_unit_states(states: dict[str, dict[str, str]]) -> dict[str, dict[str, str]]:
    return {role: state for role, state in states.items() if not _fixture_unit_state_is_healthy(state)}


def _require_candidate_ci_job() -> None:
    workflow = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "ci.yml"
    try:
        text = workflow.read_text(encoding="utf-8")
    except OSError as exc:
        raise RuntimeError("fixed repository CI workflow could not be checked for package-candidate") from exc
    if not _has_package_candidate_job(text):
        raise RuntimeError("acceptance blocked: fixed CI workflow is missing the required package-candidate job")


def _wait_for_fixture_units(units: dict[str, str], is_active, timeout: float) -> bool:
    if not units:
        return False
    deadline = time.monotonic() + timeout
    while True:
        if all(is_active(unit) for unit in units.values()):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(min(0.25, max(deadline - time.monotonic(), 0)))


def _write_atomic(path: Path, payload: bytes, *, mode: int = 0o600) -> None:
    temp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, mode)
    try:
        view = memoryview(payload)
        while view:
            n = os.write(fd, view)
            if n <= 0:
                raise OSError("short write in disposable fixture")
            view = view[n:]
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(temp, path)
    dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _remove_fixture_tree(root: Path) -> None:
    if not root.exists():
        return
    for path in sorted(root.rglob("*"), key=lambda item: len(item.parts), reverse=True):
        if path.is_symlink():
            path.unlink()
        elif path.is_dir():
            path.chmod(0o700)
        elif path.is_file():
            path.chmod(0o600)
    root.chmod(0o700)
    shutil.rmtree(root)


def _wheel_bytes(*, version: str, healthy: bool) -> bytes:
    package = b"HEALTHY = " + (b"True\n" if healthy else b"False\n")
    dist_info = f"jarvis_updater_systemd_fixture-{version}.dist-info"
    members = {
        "jarvis_updater_systemd_fixture/__init__.py": package,
        f"{dist_info}/METADATA": (
            "Metadata-Version: 2.1\nName: jarvis-updater-systemd-fixture\nVersion: " + version + "\n\n"
        ).encode(),
        f"{dist_info}/WHEEL": b"Wheel-Version: 1.0\nGenerator: systemd-fixture\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        f"{dist_info}/top_level.txt": b"jarvis_updater_systemd_fixture\n",
    }
    record_lines = []
    for name, payload in sorted(members.items()):
        digest = base64.urlsafe_b64encode(hashlib.sha256(payload).digest()).rstrip(b"=").decode("ascii")
        record_lines.append(f"{name},sha256={digest},{len(payload)}")
    record_lines.append(f"{dist_info}/RECORD,,")
    members[f"{dist_info}/RECORD"] = ("\n".join(record_lines) + "\n").encode()
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as wheel:
        for name, payload in sorted(members.items()):
            wheel.writestr(name, payload)
    return archive.getvalue()


class _FixtureCI:
    def __init__(self):
        self.runs: dict[int, CIRun] = {}

    def get_run(self, run_id: int) -> CIRun:
        if run_id not in self.runs:
            raise RuntimeError("fixture verifier requested an unknown synthetic CI run")
        return self.runs[run_id]


def _make_signed_stage(root: Path, label: str, healthy: bool, key: Ed25519PrivateKey, ci: _FixtureCI) -> str:
    stage_id = f"stage_{label}"
    stage_root = root / "stage-inbox"
    release_dir = stage_root / stage_id
    release_dir.mkdir(parents=True, mode=0o700)
    # PEP 427 version components are numeric; labels stay in the stage id and
    # the version is unique within this ephemeral VM.
    version = {"old": "1.0.0", "good": "1.1.0", "bad": "1.2.0"}[label]
    artifact_id = f"jarvis_updater_systemd_fixture-{version}-py3-none-any.whl"
    artifact = _wheel_bytes(version=version, healthy=healthy)
    (release_dir / artifact_id).write_bytes(artifact)
    artifact_hash = hashlib.sha256(artifact).hexdigest()
    commit = hashlib.sha256(f"{label}:{artifact_hash}:{secrets.token_hex(8)}".encode()).hexdigest()[:40]
    run_id = int(hashlib.sha256(commit.encode()).hexdigest()[:10], 16) + 1
    manifest = {
        "schema_version": 1,
        "repository": "Beykus-Y/Jarvis-Core",
        "commit": commit,
        "artifact": {"id": artifact_id, "sha256": artifact_hash},
        "attestations": {
            "ci": {"run_id": run_id, "conclusion": "success"},
            "schema_migration": {"from": "fixture-v1", "to": f"fixture-{version}", "fixture_result": "passed"},
            "backup_rollback_plan": "disposable SQLite/key/config snapshot in the same temporary runner",
        },
    }
    manifest_bytes = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    manifest_hash = hashlib.sha256(manifest_bytes).hexdigest()
    now = datetime.now(timezone.utc).replace(microsecond=0)
    approval = {
        "schema_version": 1,
        "approval_id": f"fixture_{label}_{secrets.token_hex(8)}",
        "repository": "Beykus-Y/Jarvis-Core",
        "commit": commit,
        "artifact_sha256": artifact_hash,
        "manifest_sha256": manifest_hash,
        "issued_at": now.isoformat().replace("+00:00", "Z"),
        "expires_at": (now + timedelta(minutes=20)).isoformat().replace("+00:00", "Z"),
    }
    approval_bytes = json.dumps(approval, sort_keys=True, separators=(",", ":")).encode()
    (release_dir / MANIFEST_NAME).write_bytes(manifest_bytes)
    (release_dir / MANIFEST_SIGNATURE_NAME).write_bytes(key.sign(manifest_bytes))
    (release_dir / APPROVAL_NAME).write_bytes(approval_bytes)
    (release_dir / APPROVAL_SIGNATURE_NAME).write_bytes(key.sign(approval_bytes))
    for path in release_dir.iterdir():
        path.chmod(0o400)
    release_dir.chmod(0o500)
    run = CIRun(
        run_id=run_id,
        repository="Beykus-Y/Jarvis-Core",
        workflow_name="CI",
        head_sha=commit,
        status="completed",
        conclusion="success",
        attempt=1,
        jobs=tuple(CIJob(name, "completed", "success") for name in REQUIRED_JOBS),
    )
    ci.runs[run_id] = run
    return stage_id


class _FixtureHTTPServer(HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, handler, *, current: Path, state: Path, token: str):
        self.current = current
        self.state = state
        self.token = token
        super().__init__(address, handler)


class _FixtureHandler(BaseHTTPRequestHandler):
    server: _FixtureHTTPServer

    def log_message(self, format, *args):
        # Avoid writing the test-only bearer token or request headers to logs.
        return

    def _health(self) -> tuple[bool, dict[str, Any]]:
        try:
            from jarvis_updater_systemd_fixture import HEALTHY

            worker = (self.server.state / "worker.ready").is_file()
            supervisor = (self.server.state / "supervisor.ready").is_file()
            ok = HEALTHY and worker and supervisor
            return ok, {"api": HEALTHY, "worker": worker, "supervisor": supervisor}
        except (ImportError, OSError):
            return False, {"api": False, "worker": False, "supervisor": False}

    def do_GET(self):  # noqa: N802
        if self.path != "/health":
            self.send_error(404)
            return
        healthy, payload = self._health()
        body = json.dumps(payload).encode()
        self.send_response(200 if healthy else 503)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):  # noqa: N802
        if self.path != "/mcp" or self.headers.get("Authorization") != f"Bearer {self.server.token}":
            self.send_error(401)
            return
        length = int(self.headers.get("Content-Length", "0"))
        if length < 1 or length > 4096:
            self.send_error(400)
            return
        request = json.loads(self.rfile.read(length))
        if request.get("method") != "ping" or request.get("jsonrpc") != "2.0":
            self.send_error(400)
            return
        body = json.dumps({"jsonrpc": "2.0", "id": request.get("id"), "result": {"status": "ok"}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class _SystemdFixtureTarget:
    """ApplyTarget adapter using real systemd units and only a temporary tree."""

    def __init__(self, root: Path, *, owner_name: str, reader_gid: int, units: dict[str, str], port: int, token: str):
        self.root = root
        self.owner_name = owner_name
        self.owner = pwd.getpwnam(owner_name)
        self.units = units
        self.port = port
        self.token = token
        self.reader_gid = reader_gid
        self.state = root / "state"
        self.paths = TargetPaths(
            release_root=root / "releases",
            current_link=root / "current",
            database=self.state / "fixture.db",
            encryption_key=self.state / "fixture.key",
            service_config=self.state / "fixture.env",
            backup_root=root / "backups",
            journal_root=root / "journal",
            terminal_outbox=root / "outbox",
            disposable_root=root / "disposable",
        )
        for directory in (
            self.paths.release_root,
            self.paths.backup_root,
            self.paths.journal_root,
            self.paths.disposable_root,
        ):
            directory.mkdir(mode=0o700)
        # The API unit runs as the unprivileged Actions account and must traverse
        # only the disposable release tree containing its isolated venv.
        self.paths.release_root.chmod(0o755)
        self.paths.terminal_outbox.mkdir(mode=0o750)
        os.chown(self.paths.terminal_outbox, 0, self.reader_gid)
        self.paths.terminal_outbox.chmod(0o750)
        (self.paths.disposable_root / "fixture-target.ok").write_bytes(b"SYSTEMD-FIXTURE-V1\n")
        (self.paths.disposable_root / "fixture-target.ok").chmod(0o400)
        self.state.mkdir(mode=0o750)
        os.chown(self.state, self.owner.pw_uid, self.owner.pw_gid)
        (self.state / "worker.ready").unlink(missing_ok=True)
        (self.state / "supervisor.ready").unlink(missing_ok=True)
        self.state_file = self.state / "maintenance.json"
        self._set_state(MaintenanceState("normal", 1, 0, True, True, "observed"))
        self.files = FixedTargetFilesystem(self.paths, owner_uid=0)
        self.api_server: _FixtureHTTPServer | None = None
        self.api_thread: threading.Thread | None = None
        self.current_release = "0" * 40
        self.events: list[str] = []
        self._prepare_state_files()

    def _prepare_state_files(self) -> None:
        with sqlite3.connect(self.paths.database) as db:
            db.execute("CREATE TABLE fixture_state (value TEXT NOT NULL)")
            db.execute("INSERT INTO fixture_state VALUES ('before-update')")
        self.paths.database.chmod(0o600)
        self.paths.encryption_key.write_bytes(secrets.token_bytes(32))
        self.paths.encryption_key.chmod(0o600)
        self.paths.service_config.write_text(f"FIXTURE_PORT={self.port}\n")
        self.paths.service_config.chmod(0o600)
        (self.paths.release_root / self.current_release).mkdir(mode=0o755)
        self.paths.current_link.symlink_to(f"{self.paths.release_root.name}/{self.current_release}")

    @contextmanager
    def apply_lock(self):
        lock_path = self.paths.journal_root / "apply.lock"
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.events.append("lock")
            yield
        finally:
            os.close(fd)

    def _set_state(self, state: MaintenanceState) -> None:
        data = {
            "mode": state.mode,
            "generation": state.generation,
            "active": state.active,
            "active_tasks_known": state.active_tasks_known,
            "accepting_work": state.accepting_work,
            "state": state.state,
        }
        _write_atomic(self.state_file, json.dumps(data, sort_keys=True).encode())

    def preflight(self) -> None:
        if os.geteuid() != 0 or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
            raise RuntimeError("fixture target failed hosted-runner root gate")
        if not self.root.is_absolute() or not self.paths.current_link.is_relative_to(self.root):
            raise RuntimeError("fixture target escaped its temporary root")
        if any(not unit.startswith("jarvis-updater-fixture-") for unit in self.units.values()):
            raise RuntimeError("fixture refused a non-fixture systemd unit")
        marker = self.paths.disposable_root / "fixture-target.ok"
        if marker.read_bytes() != b"SYSTEMD-FIXTURE-V1\n" or stat.S_IMODE(marker.stat().st_mode) != 0o400:
            raise RuntimeError("disposable fixture marker failed")
        self.events.append("preflight")

    def initial_release(self) -> str:
        return self.files.current_commit()

    def status(self) -> MaintenanceState:
        raw = json.loads(self.state_file.read_text())
        return MaintenanceState(
            raw["mode"],
            raw["generation"],
            raw["active"],
            raw["active_tasks_known"],
            raw["accepting_work"],
            raw["state"],
        )

    def begin_drain(self, timeout_seconds: int) -> MaintenanceState:
        if timeout_seconds < 1:
            raise RuntimeError("fixture drain received invalid timeout")
        current = self.status()
        draining = MaintenanceState("draining", current.generation + 1, 0, True, False, "observed")
        self._set_state(draining)
        fenced = MaintenanceState("health_only", draining.generation, 0, True, False, "observed")
        self._set_state(fenced)
        self.events.append("drain:health_only")
        return fenced

    def _service(self, action: str, role: str) -> None:
        unit = self.units[role]
        result = _command([SYSTEMCTL, action, unit], timeout=30, check=False)
        if action == "start" and result.returncode:
            details = _fixture_diagnostics(self.units, self.root, self.token)
            raise RuntimeError(f"fixture unit start command failed: {json.dumps(details, sort_keys=True)}")
        self.events.append(f"{action}:{role}")

    def stop_services(self) -> None:
        if self.status().mode != "health_only" or self.status().active != 0:
            raise RuntimeError("fixture services cannot stop before a closed zero-active fence")
        for role in ("api", "supervisor", "worker"):
            self._service("stop", role)
        if any(self.active(self.units[role]) for role in self.units):
            raise RuntimeError("a fixture unit stayed active after stop")

    def backup(self, update_id: str) -> Path:
        self.events.append("backup")
        return self.files.backup(update_id)

    def install(self, release: VerifiedRelease) -> Path:
        info = release.artifact_path.lstat()
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise RuntimeError("fixture wheel is not a regular file")
        digest = hashlib.sha256(release.artifact_path.read_bytes()).hexdigest()
        if digest != release.artifact_sha256:
            raise RuntimeError("fixture wheel digest changed after verification")
        final = self.paths.release_root / release.commit
        if final.exists() or final.is_symlink():
            raise RuntimeError("fixture release already exists")
        final.mkdir(mode=0o755)
        env_dir = final / ".venv"
        # The fixture's own updater modules need cryptography, which the
        # workflow installs into this interpreter. Keep the candidate wheel
        # isolated while making that test dependency available to its venv.
        venv.EnvBuilder(with_pip=True, system_site_packages=True).create(env_dir)
        pip = env_dir / "bin/pip"
        subprocess.run(
            [
                str(pip),
                "install",
                "--no-index",
                "--no-deps",
                "--disable-pip-version-check",
                "--no-cache-dir",
                str(release.artifact_path),
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=90,
            check=True,
            close_fds=True,
            env={"PATH": "/usr/bin:/bin", "PIP_NO_INDEX": "1", "PYTHONNOUSERSITE": "1"},
        )
        probe = subprocess.run(
            [str(env_dir / "bin/python"), "-c", "from jarvis_updater_systemd_fixture import HEALTHY; print(HEALTHY)"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        if probe.stdout.strip() not in {"True", "False"}:
            raise RuntimeError("offline wheel install probe returned malformed output")
        self.events.append("install:offline-wheel")
        self._migrate_fixture_state(release)
        return final

    def _migrate_fixture_state(self, release: VerifiedRelease) -> None:
        if release.approval["approval_id"].startswith("fixture_good"):
            value = "good-candidate"
        elif release.approval["approval_id"].startswith("fixture_bad"):
            value = "bad-candidate"
        else:
            value = "old-candidate"
        with sqlite3.connect(self.paths.database) as db:
            db.execute("UPDATE fixture_state SET value=?", (value,))
        self.paths.encryption_key.write_bytes(secrets.token_bytes(32))
        self.paths.service_config.write_text(
            f"FIXTURE_TOKEN={self.token}\nFIXTURE_PORT={self.port}\nCANDIDATE={value}\n"
        )
        self.events.append("migration:fixture-only")

    def switch(self, commit: str) -> None:
        self.files.switch(commit)
        self.current_release = commit
        self.events.append(f"switch:{commit}")

    def start_services(self) -> None:
        for role in ("worker", "supervisor", "api"):
            self._service("start", role)
        if _wait_for_fixture_units(self.units, self.active, UNIT_START_TIMEOUT_SECONDS):
            return
        details = _fixture_diagnostics(self.units, self.root, self.token)
        raise RuntimeError(f"fixture units did not all become active: {json.dumps(details, sort_keys=True)}")

    def _wait_authenticated_health(self) -> tuple[bool, bool]:
        deadline = time.monotonic() + HEALTH_TIMEOUT_SECONDS
        api_ok = False
        mcp_ok = False
        while time.monotonic() < deadline:
            try:
                connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=1)
                connection.request("GET", "/health")
                response = connection.getresponse()
                api_ok = response.status == 200
                response.read(4096)
                connection.close()
            except (OSError, http.client.HTTPException):
                api_ok = False
            try:
                connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=1)
                body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"})
                connection.request(
                    "POST",
                    "/mcp",
                    body=body,
                    headers={"Content-Type": "application/json", "Authorization": f"Bearer {self.token}"},
                )
                response = connection.getresponse()
                payload = json.loads(response.read(4096)) if response.status == 200 else {}
                mcp_ok = payload.get("result", {}).get("status") == "ok"
                connection.close()
            except (OSError, http.client.HTTPException, json.JSONDecodeError):
                mcp_ok = False
            if api_ok and mcp_ok and all(self.active(unit) for unit in self.units.values()):
                return api_ok, mcp_ok
            time.sleep(0.2)
        return api_ok, mcp_ok

    def health(self, generation: int) -> ApplyHealth:
        api_ok, mcp_ok = self._wait_authenticated_health()
        try:
            with sqlite3.connect(f"file:{self.paths.database}?mode=ro", uri=True) as db:
                database_ok = db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        except sqlite3.Error:
            database_ok = False
        state = self.status()
        fence_held = ApplyAdapter._matches_held_fence(state, generation)
        return ApplyHealth(
            database=database_ok,
            api=api_ok,
            mcp=mcp_ok,
            supervisor=self.active(self.units["supervisor"]),
            worker=self.active(self.units["worker"]),
            fence_held=fence_held,
        )

    def restore(self, previous_commit: str, backup: Path) -> None:
        self.files.switch(previous_commit)
        self.current_release = previous_commit
        self.files.restore(backup)
        self.events.append("restore:sqlite-key-config")

    def resume(self, generation: int) -> MaintenanceState:
        current = self.status()
        if not ApplyAdapter._matches_held_fence(current, generation):
            raise RuntimeError("fixture refused to resume with stale fence generation")
        normal = MaintenanceState("normal", generation + 1, 0, True, True, "observed")
        self._set_state(normal)
        self.events.append("resume:fixture")
        return normal

    def active(self, unit: str) -> bool:
        if unit not in self.units.values():
            raise RuntimeError("fixture refused a non-fixture unit status check")
        return _command([SYSTEMCTL, "is-active", unit], timeout=10, check=False).stdout.strip() == "active"

    def record_progress(self, release: VerifiedRelease, phase: str, generation: int, backup_id: str | None) -> None:
        payload = {
            "update_id": release.approval_id,
            "commit": release.commit,
            "phase": phase,
            "generation": generation,
            "backup_id": backup_id,
            "time": datetime.now(timezone.utc).isoformat(),
        }
        _write_atomic(self.paths.journal_root / f"{release.approval_id}.json", json.dumps(payload).encode())

    def record_outcome(self, outcome: TerminalOutcome) -> None:
        DurableOutcomeOutbox(self.paths.terminal_outbox, owner_uid=0, reader_gid=self.reader_gid).record(outcome)


def _install_units(
    root: Path,
    *,
    owner_name: str,
    units: dict[str, str],
    current: Path,
    port: int,
    installed_units: list[Path],
) -> None:
    checkout_root = Path(__file__).resolve(strict=True).parents[2]
    env_file = root / "state" / "fixture.env"
    for role, unit in units.items():
        if not unit.startswith("jarvis-updater-fixture-") or "/" in unit:
            raise RuntimeError("fixture unit name is invalid")
        unit_path = Path("/run/systemd/system") / f"{unit}.service"
        if unit_path.exists() or unit_path.is_symlink():
            raise RuntimeError("unique fixture unit unexpectedly already exists")
        loaded = _command(
            [SYSTEMCTL, "show", f"--property={UNIT_SHOW_PROPERTIES}", unit],
            timeout=10,
            check=False,
        )
        load_state = next(
            (line.partition("=")[2] for line in loaded.stdout.splitlines() if line.startswith("LoadState=")),
            "unknown",
        )
        if loaded.returncode != 0 or load_state != "not-found":
            raise RuntimeError("generated fixture unit name is already present in the system manager")
        if role == "api":
            exec_args = (
                f"{current}/.venv/bin/python -m deploy.updater.systemd_fixture "
                f"--fixture-role api --state {root}/state --current {current} --port {port}"
            )
        else:
            exec_args = (
                f"{current}/.venv/bin/python -m deploy.updater.systemd_fixture "
                f"--fixture-role {role} --state {root}/state"
            )
        contents = (
            "[Unit]\n"
            f"Description=Disposable Jarvis updater fixture {role}\n"
            "After=network.target\n"
            "[Service]\nType=simple\n"
            f"User={owner_name}\n"
            f"EnvironmentFile={env_file}\n"
            f"WorkingDirectory={checkout_root}\n"
            f"ExecStart={exec_args}\n"
            "Restart=no\nKillSignal=SIGTERM\nTimeoutStopSec=5\n"
            "NoNewPrivileges=true\nProtectSystem=strict\n"
            f"ReadWritePaths={root}/state\n"
        )
        fd = os.open(unit_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
        with os.fdopen(fd, "w") as handle:
            handle.write(contents)
            handle.flush()
            os.fsync(handle.fileno())
        installed_units.append(unit_path)
    _command([SYSTEMCTL, "daemon-reload"])


def _role_process(role: str, state: Path, current: Path | None = None, port: int | None = None) -> int:
    if role in {"worker", "supervisor"}:
        ready = state / f"{role}.ready"
        ready.write_text("ready\n")
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        try:
            signal.pause()
        finally:
            ready.unlink(missing_ok=True)
        return 0
    if role != "api" or current is None or port is None:
        return 2
    try:
        from jarvis_updater_systemd_fixture import HEALTHY  # noqa: F401
    except ImportError:
        return 3
    token = os.environ.get("FIXTURE_TOKEN", "")
    if len(token) < 32:
        return 4
    server = _FixtureHTTPServer(("127.0.0.1", port), _FixtureHandler, current=current, state=state, token=token)
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown, daemon=True).start())
    try:
        server.serve_forever(poll_interval=0.1)
    finally:
        server.server_close()
    return 0


def _find_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _create_fixture_reader_group() -> tuple[str, int]:
    group_name = f"juf-{uuid.uuid4().hex[:10]}"
    if not Path(GROUPADD).is_file() or not Path(GROUPDEL).is_file():
        raise RuntimeError("hosted VM cannot create a temporary outbox-reader group")
    subprocess.run(
        [GROUPADD, "--system", group_name],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=10,
        check=True,
        close_fds=True,
    )
    try:
        group = grp.getgrnam(group_name)
        if group.gr_gid <= 0 or group.gr_mem:
            raise RuntimeError("temporary outbox-reader group is not empty")
    except Exception:
        subprocess.run([GROUPDEL, group_name], stdin=subprocess.DEVNULL, capture_output=True, timeout=10, check=False)
        raise
    return group_name, group.gr_gid


def _verify_outbox_access(target: _SystemdFixtureTarget, group_name: str) -> None:
    outbox = DurableOutcomeOutbox(
        target.paths.terminal_outbox,
        owner_uid=0,
        reader_gid=target.reader_gid,
    )
    outcomes = outbox.read_all()
    if not outcomes:
        raise AssertionError("systemd fixture produced no durable terminal outcome")
    latest = outcomes[-1]
    path = target.paths.terminal_outbox / f"{latest.update_id}.json"
    info = path.lstat()
    if info.st_uid != 0 or info.st_gid != target.reader_gid or stat.S_IMODE(info.st_mode) != 0o440:
        raise AssertionError("durable terminal outcome has the wrong root/group/mode")
    group = grp.getgrnam(group_name)
    if group.gr_gid != target.reader_gid or group.gr_mem:
        raise AssertionError("fixture reader GID no longer matches its trusted local group")
    probe = (
        "import sys; from pathlib import Path; "
        "from deploy.updater.update_event_bridge import DurableOutcomeOutbox; "
        "DurableOutcomeOutbox(Path(sys.argv[1]), owner_uid=0, reader_gid=int(sys.argv[3])).read(sys.argv[2])"
    )

    def drop_to_control_reader() -> None:
        os.setgroups([])
        os.setgid(target.reader_gid)
        os.setuid(target.owner.pw_uid)

    can_read = subprocess.run(
        [sys.executable, "-c", probe, str(target.paths.terminal_outbox), latest.update_id, str(target.reader_gid)],
        cwd=Path(__file__).resolve().parents[2],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=10,
        check=False,
        close_fds=True,
        preexec_fn=drop_to_control_reader,
    )
    if can_read.returncode != 0:
        raise AssertionError("approved control-group reader could not read the durable outcome")

    worker_probe = (
        "import sys\n"
        "from pathlib import Path\n"
        "from deploy.updater.update_event_bridge import DurableOutcomeOutbox, UpdateVerificationError\n"
        "try:\n"
        "    DurableOutcomeOutbox(Path(sys.argv[1]), owner_uid=0, reader_gid=int(sys.argv[3])).read(sys.argv[2])\n"
        "except (PermissionError, UpdateVerificationError):\n"
        "    sys.exit(0)\n"
        "sys.exit(1)\n"
    )

    def drop_to_worker() -> None:
        os.setgroups([])
        os.setgid(target.owner.pw_gid)
        os.setuid(target.owner.pw_uid)

    denied = subprocess.run(
        [
            sys.executable,
            "-c",
            worker_probe,
            str(target.paths.terminal_outbox),
            latest.update_id,
            str(target.reader_gid),
        ],
        cwd=Path(__file__).resolve().parents[2],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=10,
        check=False,
        close_fds=True,
        preexec_fn=drop_to_worker,
    )
    if denied.returncode != 0:
        raise AssertionError("worker identity unexpectedly read the durable outcome")


def _create_target(
    root: Path, *, owner_name: str, reader_gid: int, units: dict[str, str], port: int, token: str
) -> _SystemdFixtureTarget:
    target = _SystemdFixtureTarget(
        root, owner_name=owner_name, reader_gid=reader_gid, units=units, port=port, token=token
    )
    env = f"FIXTURE_TOKEN={token}\nFIXTURE_PORT={port}\n"
    env_path = target.paths.service_config
    env_path.write_text(env)
    os.chown(env_path, target.owner.pw_uid, target.owner.pw_gid)
    env_path.chmod(0o400)
    for release_dir in target.paths.release_root.iterdir():
        release_dir.chmod(0o755)
    return target


def _read_fixture_value(database: Path) -> str:
    with sqlite3.connect(f"file:{database}?mode=ro", uri=True) as db:
        return db.execute("SELECT value FROM fixture_state").fetchone()[0]


def _test_unauthenticated_ping_is_rejected(port: int) -> None:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    conn.request("POST", "/mcp", body=b'{"jsonrpc":"2.0","id":1,"method":"ping"}')
    response = conn.getresponse()
    response.read(1024)
    conn.close()
    if response.status != 401:
        raise AssertionError("loopback fixture accepted an unauthenticated MCP ping")


def _write_test_release(root: Path, label: str, healthy: bool, key: Ed25519PrivateKey, ci: _FixtureCI) -> str:
    return _make_signed_stage(root, label, healthy, key, ci)


def _verify_fixture_release(verifier: ReleaseVerifier, stage_id: str) -> VerifiedRelease:
    release = verifier.verify(stage_id)
    _validate_manifest(release.manifest)
    return release


def _main() -> None:
    owner_name = _require_isolated_runner()
    run_id = os.environ.get("GITHUB_RUN_ID", "")
    run_attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "")
    if not (run_id.isdigit() and run_attempt.isdigit() and len(run_id) <= 20 and len(run_attempt) <= 5):
        raise RuntimeError("fixture requires bounded numeric GitHub run identity")
    run_suffix = f"{run_id}-{run_attempt}-{uuid.uuid4().hex[:8]}"
    unit_prefix = f"jarvis-updater-fixture-{run_suffix}"
    units = {role: f"{unit_prefix}-{role}" for role in ("api", "supervisor", "worker")}
    global _OWNED_FIXTURE_UNITS
    _OWNED_FIXTURE_UNITS = set(units.values())
    root = Path(tempfile.mkdtemp(prefix="jarvis-updater-systemd-fixture-"))
    root.chmod(0o755)
    reader_group: str | None = None
    reader_gid: int | None = None
    target: _SystemdFixtureTarget | None = None
    installed_units: list[Path] = []
    try:
        reader_group, reader_gid = _create_fixture_reader_group()
        if reader_gid is None:
            raise RuntimeError("temporary outbox reader group did not have a trusted GID")
        token = secrets.token_urlsafe(32)
        port = _find_loopback_port()
        key = Ed25519PrivateKey.generate()
        trust = root / "trust"
        trust.mkdir(mode=0o700)
        public_key = key.public_key().public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        (trust / "owner-test.pub.pem").write_bytes(public_key)
        (trust / "owner-test.pub.pem").chmod(0o400)
        for name in ("stage-inbox", "approval-state", "event-outbox"):
            (root / name).mkdir(mode=0o700)
        target = _create_target(
            root,
            owner_name=owner_name,
            reader_gid=reader_gid,
            units=units,
            port=port,
            token=token,
        )
        _install_units(
            root,
            owner_name=owner_name,
            units=units,
            current=target.paths.current_link,
            port=port,
            installed_units=installed_units,
        )

        ci = _FixtureCI()
        old_stage = _write_test_release(root, "old", True, key, ci)
        good_stage = _write_test_release(root, "good", True, key, ci)
        bad_stage = _write_test_release(root, "bad", False, key, ci)
        # Verify and install the starting wheel entirely offline before starting
        # the synthetic services. This is disposable seed state, not a release.
        verifier_paths = RunnerPaths(
            stage_root=root / "stage-inbox",
            pinned_public_key=trust / "owner-test.pub.pem",
            expected_root_uid=0,
            expected_stage_uid=0,
            approval_state_root=root / "approval-state",
            update_outbox_root=root / "event-outbox",
            github_actions_token=root / "unused-no-network-token",
        )
        verifier = ReleaseVerifier(verifier_paths, ci_client=ci)
        old_release = _verify_fixture_release(verifier, old_stage)
        target.install(old_release)
        target.files.switch(old_release.commit)
        target.current_release = old_release.commit
        target._migrate_fixture_state(old_release)
        target._set_state(MaintenanceState("normal", 1, 0, True, True, "observed"))
        target.start_services()
        api_ok, mcp_ok = target._wait_authenticated_health()
        if not (api_ok and mcp_ok and all(target.active(unit) for unit in units.values())):
            details = _fixture_diagnostics(units, root, token)
            raise RuntimeError(
                f"initial synthetic systemd service health failed: {json.dumps(details, sort_keys=True)}"
            )
        initial_unit_states = _fixture_unit_states(units)
        if _unhealthy_fixture_unit_states(initial_unit_states):
            details = _fixture_diagnostics(units, root, token)
            raise RuntimeError(f"initial fixture unit states are not healthy: {json.dumps(details, sort_keys=True)}")
        _test_unauthenticated_ping_is_rejected(port)

        ledger = ReplayLedger(root / "approval-state", owner_uid=0)
        adapter = ApplyAdapter(
            verifier,
            ledger,
            target,
            enabled=True,
            disposable_target_confirmed=True,
        )

        good_release = verifier.verify(good_stage)
        good_result = adapter.apply(good_stage)
        if good_result.status != "succeeded" or target.current_release != good_release.commit:
            details = _fixture_diagnostics(units, root, token)
            raise AssertionError(
                f"healthy systemd fixture cutover failed: {good_result.status}; {json.dumps(details, sort_keys=True)}"
            )
        if _read_fixture_value(target.paths.database) != "good-candidate":
            raise AssertionError("successful cutover did not preserve the migrated fixture value")
        if not all(target.active(unit) for unit in units.values()):
            raise AssertionError("successful cutover left a fixture service inactive")
        successful_unit_states = _fixture_unit_states(units)
        if _unhealthy_fixture_unit_states(successful_unit_states):
            details = _fixture_diagnostics(units, root, token)
            raise AssertionError(f"successful cutover unit states failed: {json.dumps(details, sort_keys=True)}")

        before_failed_apply = target.current_release
        before_value = _read_fixture_value(target.paths.database)
        before_key = target.paths.encryption_key.read_bytes()
        before_config = target.paths.service_config.read_bytes()
        bad_release = verifier.verify(bad_stage)
        bad_result = adapter.apply(bad_stage)
        if bad_result.status != "rolled_back" or target.current_release != before_failed_apply:
            details = _fixture_diagnostics(units, root, token)
            raise AssertionError(
                f"failed health gate did not roll back fixture release: {bad_result.status}; "
                f"{json.dumps(details, sort_keys=True)}"
            )
        if _read_fixture_value(target.paths.database) != before_value:
            raise AssertionError("failed health gate did not restore the disposable SQLite snapshot")
        if (
            target.paths.encryption_key.read_bytes() != before_key
            or target.paths.service_config.read_bytes() != before_config
        ):
            raise AssertionError("failed health gate did not restore fixture key/config bytes")
        if not all(target.active(unit) for unit in units.values()):
            raise AssertionError("rollback left a fixture service inactive")
        rollback_unit_states = _fixture_unit_states(units)
        if _unhealthy_fixture_unit_states(rollback_unit_states):
            details = _fixture_diagnostics(units, root, token)
            raise AssertionError(f"rollback unit states failed: {json.dumps(details, sort_keys=True)}")
        if not any(event.startswith(f"switch:{bad_release.commit}") for event in target.events):
            raise AssertionError("failure scenario never cut over to the bad candidate")
        _verify_outbox_access(target, reader_group)
        report = {
            "result": "passed",
            "runner_environment": os.environ["RUNNER_ENVIRONMENT"],
            "pid1": "systemd",
            "systemd_manager_state": SYSTEMD_MANAGER_STATE,
            "systemd_manager_version": SYSTEMD_MANAGER_VERSION,
            "systemd_manager_api_responded": True,
            "unit_operations_scoped_to_fixture": True,
            "units": sorted(units.values()),
            "unit_states": {
                "initial": initial_unit_states,
                "after_success": successful_unit_states,
                "after_rollback": rollback_unit_states,
            },
            "loopback_only": True,
            "authenticated_mcp": True,
            "offline_wheel_install": True,
            "success_cutover": good_result.status,
            "failed_cutover": bad_result.status,
            "db_key_config_restored": True,
            "outbox_reader_group": reader_group,
            "outbox_read_allowed_to_group": True,
            "outbox_read_denied_to_worker": True,
            "native_runtime_fence": False,
            "production_apply": False,
        }
        try:
            _require_candidate_ci_job()
        except RuntimeError:
            report["result"] = "blocked"
            report["ci_package_candidate"] = False
            print(json.dumps(report, sort_keys=True))
            raise
        report["ci_package_candidate"] = True
        print(json.dumps(report, sort_keys=True))
    finally:
        active_units: list[str] = []
        for unit_path in installed_units:
            _command([SYSTEMCTL, "stop", unit_path.stem], timeout=20, check=False)
            if _command([SYSTEMCTL, "is-active", unit_path.stem], timeout=10, check=False).stdout.strip() == "active":
                _command([SYSTEMCTL, "kill", "--signal=SIGKILL", unit_path.stem], timeout=10, check=False)
                _command([SYSTEMCTL, "stop", unit_path.stem], timeout=20, check=False)
            if _command([SYSTEMCTL, "is-active", unit_path.stem], timeout=10, check=False).stdout.strip() == "active":
                active_units.append(unit_path.stem)
        if active_units:
            raise RuntimeError(f"fixture services did not stop during cleanup: {','.join(active_units)}")
        any_removed = False
        for unit_path in installed_units:
            try:
                info = unit_path.lstat()
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_uid != 0:
                raise RuntimeError("refusing to clean an unexpected fixture unit file")
            unit_path.unlink()
            any_removed = True
        if any_removed:
            _command([SYSTEMCTL, "daemon-reload"], timeout=30)
            for unit_path in installed_units:
                _command([SYSTEMCTL, "reset-failed", unit_path.stem], timeout=10, check=False)
        if reader_group is not None:
            if not reader_group.startswith("juf-"):
                raise RuntimeError("refusing to delete a non-fixture group")
            subprocess.run(
                [GROUPDEL, reader_group], stdin=subprocess.DEVNULL, capture_output=True, timeout=10, check=True
            )
        _remove_fixture_tree(root)


def main() -> None:
    if len(sys.argv) >= 2 and sys.argv[1] == "--fixture-role":
        _require_checkout_working_directory()
        if len(sys.argv) == 9 and sys.argv[3] == "--state" and sys.argv[5] == "--current" and sys.argv[7] == "--port":
            raise SystemExit(_role_process(sys.argv[2], Path(sys.argv[4]), Path(sys.argv[6]), int(sys.argv[8])))
        if len(sys.argv) == 5 and sys.argv[3] == "--state" and sys.argv[2] in {"worker", "supervisor"}:
            raise SystemExit(_role_process(sys.argv[2], Path(sys.argv[4])))
        raise SystemExit(2)
    if len(sys.argv) != 1:
        raise SystemExit("fixture accepts no user-supplied target or command arguments")
    _main()


if __name__ == "__main__":
    main()
