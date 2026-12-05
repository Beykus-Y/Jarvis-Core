"""Bootstrap a disposable systemd runtime and exercise the installed CLI.

This test-only harness is restricted to a fresh GitHub-hosted Ubuntu systemd
runner. It delegates exact producer/artifact preflight to
``direct_updater_consumer``, installs only those exact artifacts, provisions
ephemeral root-owned trust/config/stages, and invokes the installed CLI. It is
not included in the product package.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import hmac
import http.server
import json
import os
import pwd
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from datetime import datetime, timedelta, timezone
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / ".github/scripts"))
sys.path.insert(0, str(ROOT / "src"))

import direct_updater_consumer as consumer  # noqa: E402

from deploy.updater.operator_config import example_config  # noqa: E402
from deploy.updater.update_event_bridge import validate_outcome  # noqa: E402

OUTBOX = Path("/var/lib/jarvis-core-updater/update-outbox")
EXPECTED = {"success": "succeeded", "forced_rollback": "rolled_back"}
UPDATER_CONFIG = Path("/etc/jarvis-core-updater")
UPDATER_STATE = Path("/var/lib/jarvis-core-updater")
APP_RELEASE_ROOT = Path("/opt/jarvis-core-releases")
APP_CURRENT = Path("/opt/jarvis-core-current")
UPDATER_RELEASE_ROOT = Path("/opt/jarvis-core-updater/releases")
APP_DATABASE = Path("/var/lib/jarvis-core/jarvis.db")
UNITS = (
    "jarvis-core.service",
    "jarvis-core-supervisor.service",
    "jarvis-core-worker.service",
)
TEST_PASSWORD = "disposable-actions-runner-password-only"
CALLBACK_TIMEOUT_SECONDS = 45


def _load_runtime_fixture():
    source = ROOT / ".github/scripts/accept_installed_release_systemd.py"
    spec = spec_from_file_location("jarvis_disposable_installed_runtime", source)
    if spec is None or spec.loader is None:
        raise consumer.ConsumerExecutionBlocked("installed runtime fixture is unavailable")
    module = module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _validate_systemd_manager_probe(state_result, api_result) -> dict[str, str] | None:
    """Accept running/degraded/starting (with exact exit codes) when the systemd Manager API responds."""
    state = state_result.stdout.strip()
    expected_codes = {"running": 0, "degraded": 1, "starting": 1}
    api_version = api_result.stdout.strip()
    if (
        state not in expected_codes
        or state_result.returncode != expected_codes[state]
        or api_result.returncode != 0
        or not api_version
    ):
        return None
    return {"state": state, "manager_api": "reachable", "manager_version": api_version}


def _assert_systemd_manager(fixture) -> dict[str, str]:
    """Require an operational manager; wait briefly if a fresh VM is still finishing boot."""
    deadline = time.monotonic() + 30.0
    while True:
        state_result = fixture._run(
            ["/usr/bin/systemctl", "is-system-running"],
            check=False,
            timeout=10,
        )
        api_result = fixture._run(
            ["/usr/bin/systemctl", "show", "--property=Version", "--value"],
            check=False,
            timeout=10,
        )
        probe = _validate_systemd_manager_probe(state_result, api_result)
        raw_state = state_result.stdout.strip()
        if probe is not None or raw_state != "starting" or time.monotonic() >= deadline:
            break
        time.sleep(1.0)
    safe_state = raw_state if raw_state in {"running", "degraded", "starting"} else "unknown"
    print(
        "disposable systemd preflight: "
        f"state={safe_state} manager_api={'reachable' if probe else 'unavailable'}"
        f" manager_version={probe['manager_version'] if probe else 'unknown'}",
        flush=True,
    )
    if probe is None:
        raise consumer.ConsumerExecutionBlocked("disposable systemd manager/API is not operational")
    return probe


def _assert_runner_workspace(fixture) -> dict[str, str]:
    """Require a fresh hosted checkout, systemd API, and exact runner temp layout."""
    fixture._assert_runner()
    workspace = Path(os.environ.get("GITHUB_WORKSPACE", "")).resolve(strict=True)
    runner_temp = Path(os.environ.get("RUNNER_TEMP", "")).resolve(strict=True)
    hosted_work_root = Path("/home/runner/work").resolve(strict=True)
    hosted_temp_root = Path("/home/runner/work/_temp").resolve(strict=True)
    if (
        ROOT.resolve(strict=True) != workspace
        or not workspace.is_relative_to(hosted_work_root)
        or runner_temp != hosted_temp_root
        or not (workspace / ".git").exists()
    ):
        raise consumer.ConsumerExecutionBlocked("runner workspace is not the expected disposable GitHub checkout")
    return _assert_systemd_manager(fixture)


def _preflight_disposable(inputs: consumer.ValidatedInputs, fixture=None):
    """Prove this is a fresh hosted systemd VM before any privileged mutation."""
    fixture = fixture or _load_runtime_fixture()
    _assert_runner_workspace(fixture)
    fixture._preflight_fixed_paths(inputs.commit)
    if fixture._group_exists("jarvis-control"):
        raise consumer.ConsumerExecutionBlocked("disposable runner already contains the updater control group")
    for candidate in (
        UPDATER_CONFIG,
        UPDATER_STATE,
        Path("/var/backups/jarvis-core-updater"),
        Path("/etc/jarvis-core-updater/disposable-target"),
    ):
        if candidate.exists() or candidate.is_symlink():
            raise consumer.ConsumerExecutionBlocked("disposable runner has a fixed updater path collision")
    return fixture


def _extract_candidate_inputs(inputs: consumer.ValidatedInputs, app_dir: Path, updater_dir: Path) -> None:
    """Materialize only the exact, previously validated artifact members."""
    app_name = f"jarvis-core-offline-{inputs.commit}.tar.zst"
    runtime_name = f"jarvis-core-updater-runtime-{inputs.commit}.tar.zst"
    with zipfile.ZipFile(inputs.artifact_paths["offline_bundle"]) as archive:
        app_members = consumer._archive_bytes(archive, {"candidate-evidence.json", app_name})
    with zipfile.ZipFile(inputs.artifact_paths["updater_runtime"]) as archive:
        runtime_members = consumer._archive_bytes(archive, {"updater-evidence.json", runtime_name})
    for directory, members in (
        (app_dir, app_members),
        (updater_dir, runtime_members),
    ):
        directory.mkdir(mode=0o700, parents=True, exist_ok=False)
        for name, data in members.items():
            (directory / name).write_bytes(data)


def _write_root_file(path: Path, data: bytes, mode: int = 0o400) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, mode)
    try:
        with os.fdopen(fd, "wb", closefd=False) as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
    finally:
        os.close(fd)


def _signed_stage_members(
    inputs: consumer.ValidatedInputs,
    scenario: str,
    bundle: bytes,
    private_key: Ed25519PrivateKey,
    *,
    now: datetime | None = None,
) -> dict[str, bytes]:
    if scenario not in EXPECTED or hashlib.sha256(bundle).hexdigest() != inputs.bundle_sha256:
        raise consumer.ConsumerInputError("test stage scenario or bundle digest is invalid")
    issued = now or datetime.now(timezone.utc).replace(microsecond=0)
    bundle_name = f"jarvis-core-offline-{inputs.commit}.tar.zst"
    manifest = {
        "schema_version": 1,
        "repository": consumer.EXPECTED_REPOSITORY,
        "commit": inputs.commit,
        "artifact": {"id": bundle_name, "sha256": inputs.bundle_sha256},
        "attestations": {
            "ci": {"run_id": inputs.producer_run_id, "conclusion": "success"},
            "schema_migration": {"from": "v4-fixture", "to": "v5-fixture", "fixture_result": "passed"},
            "backup_rollback_plan": "Disposable runner SQLite online backup; restore only while fence is confirmed.",
        },
    }
    manifest_bytes = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    approval = {
        "schema_version": 1,
        "approval_id": f"cli_{scenario}_{inputs.producer_run_id}",
        "repository": consumer.EXPECTED_REPOSITORY,
        "commit": inputs.commit,
        "artifact_sha256": inputs.bundle_sha256,
        "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
        "issued_at": issued.isoformat().replace("+00:00", "Z"),
        "expires_at": (issued + timedelta(minutes=20)).isoformat().replace("+00:00", "Z"),
        "run_attempt": inputs.producer_attempt,
    }
    approval_bytes = json.dumps(approval, sort_keys=True, separators=(",", ":")).encode()
    return {
        "release-manifest.json": manifest_bytes,
        "release-manifest.sig": private_key.sign(manifest_bytes),
        "approval-ticket.json": approval_bytes,
        "approval-ticket.sig": private_key.sign(approval_bytes),
        bundle_name: bundle,
    }


def _prepare_cli_trust(inputs: consumer.ValidatedInputs, github_token: str) -> None:
    """Create temporary owner trust, token files, and two one-use signed stages."""
    if os.geteuid() != 0:
        raise consumer.ConsumerExecutionBlocked("root-owned CLI fixture requires disposable runner root")
    if not github_token or "\n" in github_token or "\r" in github_token:
        raise consumer.ConsumerExecutionBlocked("existing job-scoped GITHUB_TOKEN is unavailable")
    try:
        stage_uid = pwd.getpwnam("jarvis-core").pw_uid
    except KeyError as exc:
        raise consumer.ConsumerExecutionBlocked("installed runtime fixture did not create jarvis-core") from exc

    UPDATER_CONFIG.mkdir(mode=0o755, parents=True, exist_ok=False)
    UPDATER_STATE.mkdir(mode=0o755, parents=True, exist_ok=False)
    for name in ("state", "apply-journal", "staged"):
        (UPDATER_STATE / name).mkdir(mode=0o700)
    OUTBOX.mkdir(mode=0o750)
    shutil.chown(OUTBOX, user="root", group="jarvis-control")
    for directory in (
        Path("/var/backups/jarvis-core-updater"),
        Path("/etc/jarvis-core-updater/disposable-target"),
    ):
        directory.mkdir(mode=0o700, parents=True, exist_ok=False)

    private_key = Ed25519PrivateKey.generate()
    public_key = private_key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    _write_root_file(UPDATER_CONFIG / "owner-ed25519.pub", public_key)
    _write_root_file(UPDATER_CONFIG / "github-actions-read-token", github_token.encode("ascii"))
    operator = example_config(inputs.commit, inputs.bundle_sha256)
    _write_root_file(
        UPDATER_CONFIG / "operator.json",
        json.dumps(operator, sort_keys=True, separators=(",", ":")).encode(),
    )

    stage_root = UPDATER_STATE / "staged"
    bundle_name = f"jarvis-core-offline-{inputs.commit}.tar.zst"
    with zipfile.ZipFile(inputs.artifact_paths["offline_bundle"]) as archive:
        bundle = consumer._archive_bytes(archive, {"candidate-evidence.json", bundle_name})[bundle_name]
    if hashlib.sha256(bundle).hexdigest() != inputs.bundle_sha256:
        raise consumer.ConsumerInputError("official bundle bytes no longer match validated producer digest")

    for scenario, stage_id in inputs.scenario_stages.items():
        stage = stage_root / stage_id
        stage.mkdir(mode=0o700)
        members = _signed_stage_members(inputs, scenario, bundle, private_key)
        for name, data in members.items():
            _write_root_file(stage / name, data)
            os.chown(stage / name, stage_uid, -1)
        os.chown(stage, stage_uid, -1)
        os.chmod(stage, 0o500)


def _mint_oauth_access_token(app_release: Path, scopes: str) -> str:
    """Mint an ephemeral loopback OAuth token for one fixed disposable scope set."""
    if scopes not in {"jarvis.read jarvis.maintenance", "jarvis.read jarvis.write"}:
        raise consumer.ConsumerExecutionBlocked("disposable OAuth scope set is not allowlisted")
    source = r"""import asyncio, base64, hashlib, secrets
from urllib.parse import parse_qs, urlsplit
import httpx2

BASE = "http://127.0.0.1:8765"
PASSWORD = "disposable-actions-runner-password-only"
SCOPES = __import__("os").environ["JARVIS_ACCEPTANCE_SCOPES"]

async def main():
    async with httpx2.AsyncClient(timeout=8, follow_redirects=False) as http:
        metadata = await http.get(BASE + "/.well-known/oauth-authorization-server")
        assert metadata.status_code == 200
        redirect = "http://127.0.0.1:49152/acceptance"
        registration = await http.post(BASE + "/register", json={
            "client_name":"disposable direct updater acceptance",
            "redirect_uris":[redirect], "token_endpoint_auth_method":"none",
            "grant_types":["authorization_code","refresh_token"], "response_types":["code"],
            "scope":SCOPES})
        assert registration.status_code == 201
        client = registration.json()["client_id"]
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        auth = await http.get(BASE + "/authorize", params={
            "response_type":"code", "client_id":client, "redirect_uri":redirect,
            "code_challenge":challenge, "code_challenge_method":"S256", "state":"fixture",
            "scope":SCOPES, "resource":BASE + "/mcp"})
        assert auth.status_code == 302
        login_url = auth.headers["location"]
        login_page = await http.get(login_url)
        assert login_page.status_code == 200
        request_id = parse_qs(urlsplit(login_url).query)["request_id"][0]
        login = await http.post(BASE + "/oauth/login", data={"request_id":request_id,"password":PASSWORD})
        assert login.status_code == 303
        code = parse_qs(urlsplit(login.headers["location"]).query)["code"][0]
        token = await http.post(BASE + "/token", data={
            "grant_type":"authorization_code", "code":code, "redirect_uri":redirect,
            "client_id":client, "code_verifier":verifier})
        assert token.status_code == 200
        return token.json()["access_token"]

print(asyncio.run(main()))
"""
    result = subprocess.run(
        [str(app_release / ".venv/bin/python"), "-c", source],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
        cwd="/tmp",
        env={**os.environ, "PYTHONNOUSERSITE": "1", "JARVIS_ACCEPTANCE_SCOPES": scopes},
        check=False,
    )
    if result.returncode or not result.stdout.strip():
        raise consumer.ConsumerExecutionBlocked("disposable OAuth maintenance token bootstrap failed")
    token = result.stdout.strip()
    if "\n" in token or "\r" in token:
        raise consumer.ConsumerExecutionBlocked("OAuth token bootstrap returned malformed output")
    return token


def _mint_maintenance_token(app_release: Path) -> str:
    """Mint the narrow read+maintenance token consumed by the installed CLI."""
    token = _mint_oauth_access_token(app_release, "jarvis.read jarvis.maintenance")
    _write_root_file(UPDATER_CONFIG / "maintenance-token", token.encode())
    return token


def _subscribe_terminal(app_release: Path, token: str, callback_url: str, secret: str) -> None:
    """Create one ephemeral MCP webhook subscription through the real server."""
    source = r"""import asyncio, json, sys
import httpx2

request = json.loads(sys.stdin.read())
async def main():
    async with httpx2.AsyncClient(timeout=10, follow_redirects=False) as http:
        response = await http.post(
            "http://127.0.0.1:8765/mcp",
            headers={
                "Accept":"application/json, text/event-stream",
                "Content-Type":"application/json",
                "Authorization":"Bearer " + request["token"],
                "Mcp-Protocol-Version":"2026-07-28",
                "Mcp-Method":"events/subscribe",
            },
            json={"jsonrpc":"2.0","id":1,"method":"events/subscribe","params":{
                "name":"update.terminal","arguments":{},
                "delivery":{"mode":"webhook","url":request["callback_url"],"secret":request["secret"]},
                "_meta":{"io.modelcontextprotocol/protocolVersion":"2026-07-28",
                          "io.modelcontextprotocol/clientCapabilities":{}}}},
        )
        if response.status_code != 200:
            raise RuntimeError("subscription HTTP status was not successful")
        if "text/event-stream" in response.headers.get("content-type", ""):
            payload = next(json.loads(line[5:].strip()) for line in response.text.splitlines() if line.startswith("data:"))
        else:
            payload = response.json()
        if "error" in payload or "result" not in payload:
            raise RuntimeError("subscription response was rejected")
asyncio.run(main())
"""
    completed = subprocess.run(
        [str(app_release / ".venv/bin/python"), "-c", source],
        input=json.dumps({"token": token, "callback_url": callback_url, "secret": secret}),
        capture_output=True,
        text=True,
        timeout=20,
        cwd="/tmp",
        env={**os.environ, "PYTHONNOUSERSITE": "1"},
        check=False,
    )
    if completed.returncode:
        raise consumer.ConsumerExecutionBlocked("disposable update.terminal subscription failed")


class _TerminalCallback:
    """Loopback receiver proving signed native update.terminal deliveries."""

    def __init__(self) -> None:
        self.secret = "whsec_" + base64.b64encode(os.urandom(32)).decode("ascii")
        self._events: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        receiver = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                if self.path != "/update-terminal" or int(self.headers.get("Content-Length", "0")) > 262144:
                    self.send_error(404)
                    return
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                try:
                    payload = json.loads(body)
                    key = base64.b64decode(receiver.secret.removeprefix("whsec_"), validate=True)
                    webhook_id = self.headers["webhook-id"]
                    timestamp = self.headers["webhook-timestamp"]
                    signed = f"{webhook_id}.{timestamp}.".encode() + body
                    expected = "v1," + base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()
                    signatures = self.headers["webhook-signature"].split()
                    if not any(hmac.compare_digest(candidate, expected) for candidate in signatures):
                        raise ValueError("signature mismatch")
                    if payload.get("type") == "verification":
                        response = json.dumps({"challenge": payload.get("challenge")}).encode()
                    else:
                        if payload.get("name") != "update.terminal" or payload.get("eventId") != webhook_id:
                            raise ValueError("wrong event")
                        with receiver._lock:
                            receiver._events.append(payload)
                        response = b'{"ok":true}'
                except Exception:
                    self.send_error(400)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(response)))
                self.end_headers()
                self.wfile.write(response)

            def log_message(self, *_args) -> None:
                return

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def url(self) -> str:
        host, port = self._server.server_address
        return f"http://{host}:{port}/update-terminal"

    def wait_for(self, update_id: str, status: str, timeout: float = CALLBACK_TIMEOUT_SECONDS) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                match = next(
                    (event for event in self._events if event.get("data", {}).get("update_id") == update_id),
                    None,
                )
            if match is not None:
                if match.get("data", {}).get("status") != status:
                    raise consumer.ConsumerExecutionBlocked("delivered update.terminal status did not match CLI result")
                return match
            time.sleep(0.05)
        raise consumer.ConsumerExecutionBlocked("native update.terminal webhook delivery timed out")

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


def setup_installed_runtime(
    inputs: consumer.ValidatedInputs,
    workspace: Path,
    github_token: str = "",
    *,
    fixture=None,
):
    """Install the official artifacts and start three isolated systemd units."""
    if (
        os.geteuid() != 0
        or os.environ.get("GITHUB_ACTIONS") != "true"
        or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"
    ):
        raise consumer.ConsumerExecutionBlocked("bootstrap is restricted to a disposable hosted runner")
    fixture = _preflight_disposable(inputs, fixture)
    app_dir, updater_dir = workspace / "app-artifact", workspace / "updater-artifact"
    _extract_candidate_inputs(inputs, app_dir, updater_dir)
    app, updater, _app_meta, _updater_meta = fixture._validate_inputs(
        app_dir, updater_dir, inputs.commit, inputs.producer_run_id, inputs.producer_attempt
    )
    fixture.APP_RELEASE_ROOT.mkdir(mode=0o755, parents=True, exist_ok=True)
    fixture.UPDATER_RELEASE_ROOT.mkdir(mode=0o755, parents=True, exist_ok=True)
    app_release = fixture._install_release(app, fixture.APP_RELEASE_ROOT, inputs.commit, inputs.producer_run_id)
    updater_release = fixture._extract_updater_package(updater, fixture.UPDATER_RELEASE_ROOT / inputs.commit)
    fixture._install_owner_runtime(updater_release, inputs.commit)
    fixture.APP_CURRENT.symlink_to(Path("jarvis-core-releases") / inputs.commit)
    fixture._create_accounts_and_state(app_release)
    fixture._run(["/usr/sbin/groupadd", "--system", "jarvis-control"])
    fixture._run(["/usr/sbin/usermod", "--append", "--groups", "jarvis-control", "jarvis-core"])
    with fixture.APP_CONFIG.open("a", encoding="utf-8") as config:
        config.write("JARVIS_ALLOW_LOOPBACK_HTTP_WEBHOOKS=true\n")
    fixture._unit_contents()

    # Keep an installed baseline at a distinct exact SHA path so the CLI has
    # a real previous-release target. The copied bytes are still the official
    # bundle; the candidate directory is left absent for the updater install.
    previous = hashlib.sha1(f"disposable-baseline:{inputs.commit}".encode()).hexdigest()
    base_release = fixture.APP_RELEASE_ROOT / previous
    shutil.copytree(app_release, base_release, symlinks=False)
    fixture._stop_units()
    fixture.APP_CURRENT.unlink()
    fixture.APP_CURRENT.symlink_to(Path("jarvis-core-releases") / previous)
    fixture._clear_tree(app_release)
    fixture._start_units()
    fixture._assert_installed_services(base_release)
    fixture._probe_mcp(base_release)

    # Provision the fixed root trust directories and outbox before installing
    # any update state. No reusable token or private key is written to disk.
    _prepare_cli_trust(inputs, github_token)
    maintenance_token = _mint_maintenance_token(base_release)
    return fixture, app_release, base_release, maintenance_token


def _outcomes() -> dict[str, dict[str, Any]]:
    if OUTBOX.is_symlink() or not OUTBOX.is_dir():
        raise consumer.ConsumerExecutionBlocked("fixed terminal outbox is unavailable")
    result: dict[str, dict[str, Any]] = {}
    for path in OUTBOX.glob("*.json"):
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_size > 8192:
            raise consumer.ConsumerExecutionBlocked("terminal outbox contains an unsafe record")
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise consumer.ConsumerExecutionBlocked("terminal outbox record is invalid") from exc
        if not isinstance(record, dict) or record.get("update_id") != path.stem:
            raise consumer.ConsumerExecutionBlocked("terminal outbox record does not match its stable id")
        try:
            result[path.name] = validate_outcome(record)
        except Exception as exc:
            raise consumer.ConsumerExecutionBlocked("terminal outbox record failed schema validation") from exc
    return result


def run_acceptance(
    inputs: consumer.ValidatedInputs,
    *,
    scenarios: tuple[str, ...] = ("forced_rollback", "success"),
    after_scenario=None,
) -> dict[str, Any]:
    """Invoke the installed production CLI for explicitly selected cases."""
    if (
        not scenarios
        or any(scenario not in EXPECTED for scenario in scenarios)
        or len(set(scenarios)) != len(scenarios)
    ):
        raise consumer.ConsumerExecutionBlocked("acceptance scenario selection is invalid")
    before = _outcomes()
    observed: dict[str, dict[str, Any]] = {}
    for scenario in scenarios:
        expected = EXPECTED[scenario]
        result = consumer.apply_scenario(inputs, scenario)
        if result.get("status") != expected or result.get("commit") != inputs.commit:
            raise consumer.ConsumerExecutionBlocked(f"installed CLI returned an unexpected {scenario} result")
        after = _outcomes()
        new_records = {name: item for name, item in after.items() if name not in before}
        matching = [
            item
            for item in new_records.values()
            if item.get("commit") == inputs.commit and item.get("status") == expected
        ]
        if len(matching) != 1:
            raise consumer.ConsumerExecutionBlocked(
                f"{scenario} did not create exactly one matching durable terminal outcome"
            )
        outcome = matching[0]
        if scenario == "forced_rollback" and outcome.get("rollback") != "completed":
            raise consumer.ConsumerExecutionBlocked("forced rollback did not restore the recorded backup")
        if scenario == "success" and outcome.get("rollback") != "not_needed":
            raise consumer.ConsumerExecutionBlocked("successful apply reported an unexpected rollback")
        observed[scenario] = {
            "cli_status": result["status"],
            "commit": result["commit"],
            "rollback": result.get("rollback"),
            "terminal_update_id": outcome["update_id"],
        }
        if after_scenario is not None:
            after_scenario(scenario, outcome)
        before = after
    return observed


def _seed_sqlite_canary() -> str:
    import sqlite3

    database = APP_DATABASE
    if not database.is_file() or database.is_symlink():
        raise consumer.ConsumerExecutionBlocked("fresh disposable application database is unavailable")
    canary = f"disposable-{time.time_ns()}"
    with sqlite3.connect(database) as db:
        if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise consumer.ConsumerExecutionBlocked("fresh test SQLite failed integrity check")
        db.execute(
            "CREATE TABLE IF NOT EXISTS direct_apply_canary (singleton INTEGER PRIMARY KEY, value TEXT NOT NULL)"
        )
        db.execute("INSERT OR REPLACE INTO direct_apply_canary VALUES (1, ?)", (canary,))
    return canary


def _assert_sqlite_canary(expected: str) -> None:
    import sqlite3

    with sqlite3.connect(f"file:{APP_DATABASE}?mode=ro", uri=True) as db:
        row = db.execute("SELECT value FROM direct_apply_canary WHERE singleton=1").fetchone()
        if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or row != (expected,):
            raise consumer.ConsumerExecutionBlocked("apply did not preserve the SQLite backup canary")


def _cleanup_disposable(fixture, commit: str, base_release: Path | None, workspace: Path) -> None:
    """Remove only fixed disposable paths after the isolated job completes."""
    _assert_runner_workspace(fixture)
    with contextlib.suppress(Exception):
        fixture._stop_units()
    if base_release is not None:
        fixture._clear_tree(base_release)
    fixture._cleanup(commit)
    for path in (
        UPDATER_CONFIG,
        UPDATER_STATE,
        Path("/var/backups/jarvis-core-updater"),
        Path("/etc/jarvis-core-updater/disposable-target"),
    ):
        fixture._clear_tree(path)
    if fixture._group_exists("jarvis-control"):
        fixture._run(["/usr/sbin/groupdel", "jarvis-control"], check=False)
    shutil.rmtree(workspace, ignore_errors=True)


class _FailureInjection:
    def __init__(self, thread: threading.Thread, triggered: threading.Event, errors: list[BaseException]):
        self.thread = thread
        self.triggered = triggered
        self.errors = errors

    def wait(self, timeout: float = 90) -> None:
        self.thread.join(timeout=timeout)
        if self.thread.is_alive():
            raise consumer.ConsumerExecutionBlocked("bounded worker-health fault injection did not finish")
        if self.errors:
            raise consumer.ConsumerExecutionBlocked("disposable worker-health fault injection failed") from self.errors[
                0
            ]
        if not self.triggered.is_set():
            raise consumer.ConsumerExecutionBlocked("forced rollback was not proven by the fault injector")


def arm_forced_health_failure(candidate_commit: str) -> _FailureInjection:
    """Test-only rollback fault injector: stop worker after CLI switches release.

    The API stays alive so the updater can prove the maintenance fence and run
    its own automatic release/SQLite rollback. The caller must use this only on
    the disposable hosted runner and assert a ``rolled_back`` terminal record.
    """

    triggered = threading.Event()
    errors: list[BaseException] = []

    def inject() -> None:
        try:
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                try:
                    if APP_CURRENT.resolve(strict=True).name == candidate_commit:
                        break
                except OSError:
                    pass
                time.sleep(0.005)
            else:
                raise TimeoutError("candidate release switch was not observed")
            active_deadline = time.monotonic() + 30
            while time.monotonic() < active_deadline:
                state = subprocess.run(
                    ["/usr/bin/systemctl", "is-active", "jarvis-core-worker.service"],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                if state.returncode == 0 and state.stdout.strip() == "active":
                    import sqlite3

                    with sqlite3.connect("/var/lib/jarvis-core/jarvis.db") as db:
                        changed = db.execute(
                            "UPDATE direct_apply_canary SET value='mutated-after-backup' WHERE singleton=1"
                        ).rowcount
                    if changed != 1:
                        raise RuntimeError("canary mutation did not affect exactly one row")
                    stopped = subprocess.run(
                        ["/usr/bin/systemctl", "stop", "jarvis-core-worker.service"],
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        timeout=15,
                        check=False,
                    )
                    if stopped.returncode != 0:
                        raise RuntimeError("worker health fault stop command failed")
                    stop_deadline = time.monotonic() + 10
                    while time.monotonic() < stop_deadline:
                        state = subprocess.run(
                            ["/usr/bin/systemctl", "is-active", "jarvis-core-worker.service"],
                            stdin=subprocess.DEVNULL,
                            capture_output=True,
                            text=True,
                            timeout=5,
                            check=False,
                        )
                        if state.returncode != 0 and state.stdout.strip() != "active":
                            triggered.set()
                            return
                        time.sleep(0.01)
                    raise TimeoutError("worker unit did not become inactive after bounded stop")
                time.sleep(0.005)
            raise TimeoutError("candidate worker never became active")
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=inject, name="disposable-updater-health-fault", daemon=True)
    thread.start()
    return _FailureInjection(thread, triggered, errors)


def _assert_current_release(expected: Path) -> None:
    try:
        actual = APP_CURRENT.resolve(strict=True)
        expected = expected.resolve(strict=True)
    except OSError as exc:
        raise consumer.ConsumerExecutionBlocked("active release symlink cannot be verified") from exc
    if actual != expected:
        raise consumer.ConsumerExecutionBlocked("active release does not match the expected scenario baseline")


def _assert_terminal_delivered(callback: _TerminalCallback, outcome: dict[str, Any], expected_status: str) -> None:
    delivered = callback.wait_for(outcome["update_id"], expected_status)
    expected_data = {key: value for key, value in outcome.items() if key != "schema_version"}
    if delivered.get("data") != expected_data:
        raise consumer.ConsumerExecutionBlocked("delivered update.terminal payload does not match the durable outcome")


def _run_both_scenarios(
    inputs: consumer.ValidatedInputs,
    *,
    baseline: Path,
    canary: str,
    callback: _TerminalCallback,
    fixture,
    fault: _FailureInjection,
) -> dict[str, Any]:
    """Run rollback first, verify its recovery, then prove a successful apply."""

    def verify_case(scenario: str, outcome: dict[str, Any]) -> None:
        if scenario == "forced_rollback":
            fault.wait()
            _assert_current_release(baseline)
            _assert_sqlite_canary(canary)
            _assert_terminal_delivered(callback, outcome, "rolled_back")
            candidate = APP_RELEASE_ROOT / inputs.commit
            if candidate.exists() and not candidate.is_symlink():
                fixture._clear_tree(candidate)
        else:
            _assert_current_release(APP_RELEASE_ROOT / inputs.commit)
            _assert_sqlite_canary(canary)
            _assert_terminal_delivered(callback, outcome, "succeeded")

    return run_acceptance(
        inputs,
        scenarios=("forced_rollback", "success"),
        after_scenario=verify_case,
    )


def bootstrap_and_apply_both(inputs: consumer.ValidatedInputs) -> dict[str, Any]:
    """One command: preflight, install, then auto-rollback and success via installed CLI."""
    fixture = _preflight_disposable(inputs)
    # Keep the one short-lived job token only in this frame and fixed token
    # file; all subprocesses start after removing it from the environment.
    runner_token = os.environ.pop("GITHUB_TOKEN", "")
    if not runner_token or "\n" in runner_token or "\r" in runner_token:
        raise consumer.ConsumerExecutionBlocked("existing short-lived job token is unavailable or malformed")
    runner_temp = Path(os.environ["RUNNER_TEMP"]).resolve(strict=True)
    workspace = Path(tempfile.mkdtemp(prefix="jarvis-direct-apply-", dir=runner_temp))
    base_release = APP_RELEASE_ROOT / hashlib.sha1(f"disposable-baseline:{inputs.commit}".encode()).hexdigest()
    callback: _TerminalCallback | None = None
    fault: _FailureInjection | None = None
    try:
        fixture, _app_release, base_release, _maintenance_token = setup_installed_runtime(
            inputs, workspace, runner_token, fixture=fixture
        )
        callback = _TerminalCallback()
        subscription_token = _mint_oauth_access_token(base_release, "jarvis.read jarvis.write")
        _subscribe_terminal(base_release, subscription_token, callback.url, callback.secret)
        del subscription_token
        canary = _seed_sqlite_canary()
        fault = arm_forced_health_failure(inputs.commit)
        return _run_both_scenarios(
            inputs,
            baseline=base_release,
            canary=canary,
            callback=callback,
            fixture=fixture,
            fault=fault,
        )
    finally:
        injector_stopped = True
        if fault is not None and fault.thread.is_alive():
            fault.thread.join(timeout=75)
            injector_stopped = not fault.thread.is_alive()
        if callback is not None:
            with contextlib.suppress(Exception):
                callback.close()
        # Never race cleanup/systemctl with a still-running fault injector.
        if injector_stopped:
            _cleanup_disposable(fixture, inputs.commit, base_release, workspace)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Bootstrap and run installed direct-apply on a disposable runner.")
    parser.add_argument("--evidence", type=Path, default=consumer.PIN_FILE)
    parser.add_argument("--offline-bundle-zip", type=Path, required=True)
    parser.add_argument("--updater-runtime-zip", type=Path, required=True)
    parser.add_argument("--candidate-metadata-zip", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        # Reuse the established producer/artifact verifier. Bootstrap then
        # installs only these exact official bytes and invokes the real CLI.
        validated = consumer.validate_inputs(
            args.evidence,
            {
                "offline_bundle": args.offline_bundle_zip,
                "updater_runtime": args.updater_runtime_zip,
                "candidate_metadata": args.candidate_metadata_zip,
            },
        )
        results = bootstrap_and_apply_both(validated)
        print(json.dumps({"status": "passed", "scenarios": results}, sort_keys=True))
        return 0
    except (consumer.ConsumerInputError, consumer.ConsumerExecutionBlocked, OSError, RuntimeError) as exc:
        print(json.dumps({"status": "blocked", "reason": str(exc)}, sort_keys=True), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
