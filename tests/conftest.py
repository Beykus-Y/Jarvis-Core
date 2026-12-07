from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx2
import pytest
import uvicorn

from jarvis_core.app import JarvisApplication, create_application
from jarvis_core.config import Settings

TEST_SECRET_BYTES = b"0123456789abcdef0123456789abcdef"
TEST_SECRET = "whsec_" + base64.b64encode(TEST_SECRET_BYTES).decode("ascii")


def modern_meta() -> dict[str, Any]:
    return {
        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
        "io.modelcontextprotocol/clientCapabilities": {},
    }


def modern_params(params: dict[str, Any] | None = None) -> dict[str, Any]:
    value = dict(params or {})
    value["_meta"] = modern_meta()
    return value


class RunningServer:
    def __init__(self, application: JarvisApplication | Callable[[int], JarvisApplication]) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", 0))
        sock.listen(128)
        self._sock = sock
        self.port = sock.getsockname()[1]
        self.application = application(self.port) if callable(application) else application
        self._server = uvicorn.Server(
            uvicorn.Config(self.application.app, log_level="error", access_log=False, lifespan="on")
        )
        self._thread = threading.Thread(
            target=self._server.run, kwargs={"sockets": [sock]}, daemon=True, name="jarvis-test-server"
        )
        self._thread.start()
        deadline = time.monotonic() + 10
        while not self._server.started and time.monotonic() < deadline:
            time.sleep(0.02)
        if not self._server.started:
            raise RuntimeError("Test MCP server did not start")

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def url(self) -> str:
        return self.base_url + "/mcp"

    def stop(self) -> None:
        if not self._thread.is_alive():
            return
        self._server.should_exit = True
        self._thread.join(timeout=10)
        if self._thread.is_alive():
            raise RuntimeError("Test MCP server did not stop")
        self._sock.close()


class OwnedSubprocess:
    """A test-owned command whose lifetime is bounded by this process's pipe."""

    def __init__(
        self,
        argv: list[str],
        *,
        state_path: Path,
        log_path: Path,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
    ) -> None:
        self.argv = argv
        self.state_path = state_path
        self.log_path = log_path
        self.cwd = cwd
        self.env = env
        self._guard: subprocess.Popen[bytes] | None = None
        self._owner_fd: int | None = None

    def start(self) -> None:
        if self._guard is not None:
            raise RuntimeError("Owned subprocess already started")
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.unlink(missing_ok=True)
        owner_read_fd, owner_write_fd = os.pipe()
        guard_path = Path(__file__).with_name("subprocess_owner_guard.py")
        try:
            with self.log_path.open("ab") as output:
                self._guard = subprocess.Popen(
                    [sys.executable, str(guard_path), str(owner_read_fd), str(self.state_path), "--", *self.argv],
                    cwd=self.cwd,
                    env=self.env,
                    stdin=subprocess.DEVNULL,
                    stdout=output,
                    stderr=subprocess.STDOUT,
                    pass_fds=(owner_read_fd,),
                    start_new_session=True,
                )
            self._owner_fd = owner_write_fd
        except BaseException:
            os.close(owner_write_fd)
            raise
        finally:
            os.close(owner_read_fd)

    def state(self) -> dict[str, object] | None:
        try:
            return json.loads(self.state_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            return None

    def _wait_for_state(self, *names: str, timeout: float = 10.0) -> dict[str, object]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            state = self.state()
            if state is not None and state.get("state") in names:
                return state
            if self._guard is not None and self._guard.poll() is not None:
                raise RuntimeError(f"Subprocess owner guard exited before reporting state: {state!r}")
            time.sleep(0.01)
        raise RuntimeError(f"Subprocess owner guard did not report {names!r}: {self.state()!r}")

    @property
    def pid(self) -> int:
        state = self._wait_for_state("running", "child_exited", "owner_closed")
        return int(state["pid"])

    @property
    def guard_pid(self) -> int:
        if self._guard is None:
            raise RuntimeError("Owned subprocess not started")
        return self._guard.pid

    def alive(self) -> bool:
        state = self.state()
        if state is not None and state.get("state") in {"child_exited", "owner_closed", "owner_closed_before_start"}:
            return False
        return self._guard is not None and self._guard.poll() is None

    def crash_child_only(self) -> None:
        pid = self.pid
        os.kill(pid, signal.SIGKILL)
        self._wait_for_state("child_exited", timeout=10)

    def stop(self, *, force: bool = False) -> None:
        if force and self._guard is not None:
            try:
                state = self._wait_for_state("running", "child_exited", "owner_closed")
            except RuntimeError:
                state = self.state()
            if state is not None and isinstance(state.get("pid"), int):
                with suppress(ProcessLookupError):
                    os.killpg(int(state["pid"]), signal.SIGKILL)
        if self._owner_fd is not None:
            os.close(self._owner_fd)
            self._owner_fd = None
        if self._guard is None:
            return
        try:
            self._guard.wait(timeout=15)
        except subprocess.TimeoutExpired as exc:
            state = self.state()
            if state is not None and isinstance(state.get("pid"), int):
                with suppress(ProcessLookupError):
                    os.killpg(int(state["pid"]), signal.SIGKILL)
            self._guard.kill()
            self._guard.wait(timeout=5)
            raise RuntimeError("Subprocess owner guard failed to stop after owner pipe closed") from exc
        self._guard = None


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        data_dir=tmp_path / "state",
        allow_loopback_http_webhooks=True,
        webhook_retry_base_seconds=0.01,
        webhook_retry_max_seconds=0.05,
        event_worker_poll_seconds=0.01,
    )


@pytest.fixture(autouse=True)
def test_only_update_outbox_root(tmp_path: Path, monkeypatch):
    """Keep tests from ever reading a host updater outbox."""
    import jarvis_core.update_events as update_events_module

    monkeypatch.setattr(update_events_module, "UPDATE_OUTBOX_ROOT", tmp_path / "update-outbox")


@pytest.fixture
def server_factory():
    running: list[RunningServer] = []

    def start(settings: Settings, *, public_url_from_bind: bool = False) -> RunningServer:
        if public_url_from_bind:

            def build(port: int) -> JarvisApplication:
                bound = replace(
                    settings,
                    port=port,
                    public_base_url=f"http://127.0.0.1:{port}",
                )
                return create_application(bound)

            server = RunningServer(build)
        else:
            server = RunningServer(create_application(settings))
        running.append(server)
        return server

    yield start
    for server in running:
        with suppress(RuntimeError):
            server.stop()


@pytest.fixture
def server(settings: Settings, server_factory) -> RunningServer:
    return server_factory(settings)


def _verify_standard_webhook(secret: str, headers: dict[str, str], body: bytes) -> bool:
    key = base64.b64decode(secret.removeprefix("whsec_"))
    webhook_id = headers["webhook-id"]
    timestamp = headers["webhook-timestamp"]
    signed = f"{webhook_id}.{timestamp}.".encode() + body
    expected = base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()
    candidates = headers["webhook-signature"].split()
    return any(candidate == "v1," + expected for candidate in candidates)


class CallbackReceiver:
    """Local callback endpoint used to exercise real signed deliveries."""

    def __init__(
        self,
        secret: str = TEST_SECRET,
        *,
        challenge_echo: str = "correct",
        event_status: int = 200,
        fail_events: int = 0,
    ) -> None:
        self.secret = secret
        self.challenge_echo = challenge_echo
        self.event_status = event_status
        self.fail_events = fail_events
        self.event_attempts = 0
        self.requests: list[dict[str, Any]] = []
        self.verifications: list[dict[str, Any]] = []
        self.events: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        receiver = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length)
                headers = {key.lower(): value for key, value in self.headers.items()}
                payload = json.loads(body)
                valid = "webhook-signature" in headers and _verify_standard_webhook(receiver.secret, headers, body)
                record = {
                    "headers": headers,
                    "body": body,
                    "payload": payload,
                    "signature_valid": valid,
                }
                with receiver._lock:
                    receiver.requests.append(record)
                if payload.get("type") == "verification":
                    with receiver._lock:
                        receiver.verifications.append(record)
                    if receiver.challenge_echo == "correct":
                        response = json.dumps({"challenge": payload.get("challenge")}).encode()
                        status = 200
                    elif receiver.challenge_echo == "wrong":
                        response = b'{"challenge":"not-the-same-value"}'
                        status = 200
                    else:
                        response = b"{}"
                        status = 400
                else:
                    with receiver._lock:
                        receiver.event_attempts += 1
                        fail = receiver.event_attempts <= receiver.fail_events
                        if not fail:
                            receiver.events.append(record)
                    response = b'{"ok":true}'
                    status = 500 if fail else receiver.event_status
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(response)))
                self.end_headers()
                self.wfile.write(response)

            def log_message(self, *_args) -> None:
                return

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._httpd.server_address[1]}/mcp-events/callback"

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)


@pytest.fixture
def callback_receiver():
    receiver = CallbackReceiver()
    yield receiver
    receiver.close()


async def rpc(
    http: httpx2.AsyncClient,
    url: str,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    modern: bool = True,
    request_id: int = 1,
    session_id: str | None = None,
    extra_headers: dict[str, str] | None = None,
) -> httpx2.Response:
    body: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        body["params"] = params
    headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }
    if modern:
        headers["Mcp-Protocol-Version"] = "2026-07-28"
        headers["Mcp-Method"] = method
    if session_id:
        headers["Mcp-Session-Id"] = session_id
    if extra_headers:
        headers.update(extra_headers)
    return await http.post(url, json=body, headers=headers)


async def wait_for(predicate, *, timeout: float = 8.0, interval: float = 0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        await asyncio.sleep(interval)
    raise AssertionError("Condition was not met before timeout")


def read_json(response: httpx2.Response) -> dict[str, Any]:
    content_type = response.headers.get("content-type", "")
    if content_type.startswith("text/event-stream"):
        for line in response.text.splitlines():
            if line.startswith("data:"):
                return json.loads(line[5:].strip())
        raise AssertionError(f"No SSE data frame in response: {response.text!r}")
    return response.json()


async def subscribe_event(
    http: httpx2.AsyncClient,
    url: str,
    callback_url: str,
    *,
    name: str = "task.completed",
    arguments: dict[str, Any] | None = None,
    secret: str = TEST_SECRET,
    ttl_ms: int | None = 60_000,
    request_id: int = 10,
    modern: bool = True,
) -> httpx2.Response:
    params = {
        "name": name,
        "arguments": arguments or {},
        "delivery": {"mode": "webhook", "url": callback_url, "secret": secret},
    }
    if ttl_ms is not None:
        params["ttlMs"] = ttl_ms
    if modern:
        params = modern_params(params)
    return await rpc(http, url, "events/subscribe", params, modern=modern, request_id=request_id)


def make_settings(base: Settings, **changes) -> Settings:
    return replace(base, **changes)


class FakeOpenCode:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "fake-opencode"
        self.control_path = self.root / "fake-control.json"
        self.path.write_text(
            """#!/usr/bin/env python3
import json, os, subprocess, sys, time
from pathlib import Path
control_path = Path(__file__).resolve().with_name("fake-control.json")
control = json.loads(control_path.read_text()) if control_path.exists() else {}
if "--version" in sys.argv:
    print(control.get("version", "fake-opencode 2.4.4-test"))
    raise SystemExit(0)
if len(sys.argv) > 1 and sys.argv[1] == "session":
    sid = sys.argv[3] if len(sys.argv) > 3 else control.get("session_id", "ses_fake_export")
    print(json.dumps({"id": sid}))
    raise SystemExit(0)
if len(sys.argv) > 1 and sys.argv[1] == "api":
    counter_path = control_path.with_name("fake-api-calls.txt")
    calls = int(counter_path.read_text()) if counter_path.exists() else 0
    calls += 1
    counter_path.write_text(str(calls))
    key = "limits_after" if calls % 2 == 0 and "limits_after" in control else "limits_before"
    print(json.dumps({"data": control.get(key, {
        "workspace": {"id": "org_test", "name": "Test"},
        "go": {"rolling": {"percent": 10, "limited": False, "resetsAt": 1796398614000}},
        "budgets": [],
    })}))
    raise SystemExit(0)
if len(sys.argv) > 1 and sys.argv[1] == "run":
    if control.get("run_count_file"):
        with open(control["run_count_file"], "a", encoding="utf-8") as handle:
            handle.write("run\\n")
    if control.get("capture_git_env"):
        capture_path = Path(control["capture_git_env"])
        capture_path.write_text(json.dumps({key: os.environ.get(key) for key in (
            "GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0"
        )}))
        result = subprocess.run(["git", "status", "--short"], cwd=Path.cwd(), capture_output=True, text=True)
        capture_path.with_suffix(".probe").write_text(str(result.returncode))
    sid = control.get("session_id", "ses_fake_test")
    print(json.dumps({"type": "step_start", "sessionID": sid, "part": {"type": "step-start"}}), flush=True)
    if control.get("started_file"):
        Path(control["started_file"]).write_text("started", encoding="utf-8")
    if control.get("child"):
        child = subprocess.Popen(["sleep", "60"])
        Path.cwd().joinpath(".fake-child.pid").write_text(str(child.pid))
    delay = float(control.get("sleep_seconds", 0))
    if delay:
        time.sleep(delay)
    if control.get("release_file"):
        release_file = Path(control["release_file"])
        deadline = time.monotonic() + 60
        while not release_file.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
    text = control.get("text", "FAKE_RESULT")
    print(json.dumps({"type": "text", "sessionID": sid, "part": {"type": "text", "text": text}}), flush=True)
    print(json.dumps({
        "type": "step_finish", "sessionID": sid,
        "part": {"type": "step-finish", "reason": "stop", "cost": control.get("cost", 0.01),
                 "tokens": {"input": control.get("input_tokens", 10),
                            "output": control.get("output_tokens", 5),
                            "reasoning": control.get("reasoning_tokens", 2),
                            "cache": {"read": 3, "write": 1}}}
    }), flush=True)
    raise SystemExit(int(control.get("exit_code", 0)))
print(json.dumps({"error": "unsupported fake command", "argv": sys.argv}))
raise SystemExit(2)
"""
        )
        os.chmod(self.path, 0o755)
        self.control_path.write_text("{}")

    def set_control(self, **values) -> None:
        self.control_path.write_text(json.dumps(values))


def make_git_project(root: Path, name: str = "demo") -> Path:
    project = root / name
    project.mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=project, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=project, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=project, check=True)
    (project / "README.md").write_text("# demo\n")
    subprocess.run(["git", "add", "README.md"], cwd=project, check=True)
    subprocess.run(["git", "commit", "-qm", "initial"], cwd=project, check=True)
    return project


def agent_settings(settings: Settings, fake: FakeOpenCode, project_root: Path) -> Settings:
    return replace(
        settings,
        projects_root=project_root,
        opencode_binary=str(fake.path),
        opencode_allowed_models=("opencode/test-model",),
        agent_min_timeout_seconds=1,
        agent_default_timeout_seconds=3,
        agent_max_timeout_seconds=30,
        agent_heartbeat_seconds=1,
        agent_stale_after_seconds=10,
        agent_export_session=False,
        supervisor_poll_seconds=0.05,
    )


def supervisor_environment(settings: Settings) -> dict[str, str]:
    home = settings.data_dir / "supervisor-home"
    home.mkdir(parents=True, exist_ok=True)
    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": str(home),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "JARVIS_DATA_DIR": str(settings.data_dir),
        "JARVIS_DB_PATH": str(settings.database_path),
        "JARVIS_PUBLIC_BASE_URL": settings.public_base_url,
        "JARVIS_AUTH_MODE": "none",
        "JARVIS_PROJECTS_ROOT": str(settings.resolved_projects_root),
        "JARVIS_WORKTREES_ROOT": str(settings.resolved_worktrees_root),
        "JARVIS_ARTIFACTS_ROOT": str(settings.resolved_artifacts_root),
        "JARVIS_OPENCODE_BIN": settings.opencode_binary,
        "JARVIS_OPENCODE_ALLOWED_MODELS": ",".join(settings.opencode_allowed_models),
        "JARVIS_AGENT_MIN_TIMEOUT_SECONDS": str(settings.agent_min_timeout_seconds),
        "JARVIS_AGENT_DEFAULT_TIMEOUT_SECONDS": str(settings.agent_default_timeout_seconds),
        "JARVIS_AGENT_MAX_TIMEOUT_SECONDS": str(settings.agent_max_timeout_seconds),
        "JARVIS_AGENT_HEARTBEAT_SECONDS": str(settings.agent_heartbeat_seconds),
        "JARVIS_AGENT_STALE_AFTER_SECONDS": str(settings.agent_stale_after_seconds),
        "JARVIS_AGENT_EXPORT_SESSION": "0",
        "JARVIS_SUPERVISOR_POLL_SECONDS": str(settings.supervisor_poll_seconds),
        "JARVIS_ALLOW_LOOPBACK_HTTP_WEBHOOKS": "1",
        "JARVIS_LOG_LEVEL": "INFO",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
    }
    return env


class RunningSupervisor:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.log_path = settings.data_dir / "supervisor-test.log"
        self._owned: OwnedSubprocess | None = None

    def start(self) -> None:
        self._owned = OwnedSubprocess(
            [sys.executable, "-m", "jarvis_core.cli", "supervisor"],
            state_path=self.settings.data_dir / "supervisor-owner.json",
            log_path=self.log_path,
            env=supervisor_environment(self.settings),
        )
        self._owned.start()

    @property
    def pid(self) -> int:
        if self._owned is None:
            raise RuntimeError("supervisor not started")
        return self._owned.pid

    def alive(self) -> bool:
        return self._owned is not None and self._owned.alive()

    def stop(self, *, force: bool = False) -> None:
        if self._owned is None:
            return
        self._owned.stop(force=force)
        self._owned = None

    def crash_supervisor_only(self) -> None:
        """Kill only the supervisor target; the lifetime guard stays open for recovery."""

        if self._owned is None:
            raise RuntimeError("supervisor not started")
        self._owned.crash_child_only()


class RunningWorker:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.log_path = settings.data_dir / "worker-test.log"
        self._owned: OwnedSubprocess | None = None

    def start(self) -> None:
        worker_root = str(self.settings.worker_root)
        home = self.settings.worker_root / "home"
        home.mkdir(parents=True, exist_ok=True)
        env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": str(home),
            "JARVIS_WORKER_ROOT": worker_root,
            "JARVIS_WORKER_POLL_SECONDS": "0.05",
            "JARVIS_WORKER_HEARTBEAT_SECONDS": "1",
            "JARVIS_WORKER_CANCEL_GRACE_SECONDS": "2",
            "JARVIS_WORKER_LOG_TAIL_BYTES": "32768",
            "JARVIS_WORKER_CPU_LIMIT": "2",
            "JARVIS_WORKER_MEMORY_LIMIT_MB": "2048",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        self._owned = OwnedSubprocess(
            [sys.executable, "-m", "jarvis_core.cli", "agent-worker", "--worker-root", worker_root],
            state_path=self.settings.data_dir / "worker-owner.json",
            log_path=self.log_path,
            env=env,
        )
        self._owned.start()

    def stop(self) -> None:
        if self._owned is None:
            return
        self._owned.stop()
        self._owned = None
