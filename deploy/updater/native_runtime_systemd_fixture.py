"""Test-only native MCP maintenance fence across an isolated systemd restart.

This entry point is guarded to run only as root on a GitHub-hosted disposable
Actions VM. It creates one uniquely named API unit, one temporary SQLite data
directory, and test-only OAuth material. It never reads deploy configuration or
addresses a non-fixture unit.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import pwd
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlsplit

SYSTEMCTL = "/usr/bin/systemctl"
UNIT_PREFIX = "jarvis-native-fence-fixture-"


def _http_client_library():
    """Use the HTTP client package declared by MCP's runtime dependency."""
    import httpx2

    return httpx2


def _systemctl(action: str, unit: str, *, check: bool = True) -> subprocess.CompletedProcess[str]:
    if (
        not unit.startswith(UNIT_PREFIX)
        or "/" in unit
        or action
        not in {
            "start",
            "stop",
            "is-active",
            "daemon-reload",
            "show",
        }
    ):
        raise RuntimeError("native fixture refused an out-of-scope systemd operation")
    if action == "daemon-reload":
        argv = [SYSTEMCTL, action]
    elif action == "show":
        argv = [
            SYSTEMCTL,
            action,
            "--property=LoadState,ActiveState,SubState,Result,ExecMainCode,ExecMainStatus,MainPID",
            unit,
        ]
    else:
        argv = [SYSTEMCTL, action, unit]
    result = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30, check=False)
    if check and result.returncode:
        raise RuntimeError(f"native fixture systemd {action} failed")
    return result


def _free_loopback_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _tool_call(base_url: str, token: str, name: str, arguments: dict | None = None) -> dict:
    httpx = _http_client_library()

    response = httpx.post(
        base_url + "/mcp",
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
        timeout=10,
    )
    if response.status_code != 200:
        raise RuntimeError(f"native MCP tool {name} returned HTTP {response.status_code}")
    if response.headers.get("content-type", "").startswith("text/event-stream"):
        raw = next((line[5:].strip() for line in response.text.splitlines() if line.startswith("data:")), None)
        if raw is None:
            raise RuntimeError(f"native MCP tool {name} returned no event data")
        payload = json.loads(raw)
    else:
        payload = response.json()
    result = payload.get("result", {})
    if result.get("isError") or "error" in payload:
        raise RuntimeError(f"native MCP tool {name} returned an error")
    return result.get("structuredContent", result)


def _operator_token(base_url: str, password: str) -> str:
    httpx = _http_client_library()

    redirect_uri = "http://127.0.0.1:49153/native-systemd-fixture"
    with httpx.Client(timeout=10, follow_redirects=False) as client:
        registration = client.post(
            base_url + "/register",
            json={
                "client_name": "disposable native systemd fence fixture",
                "redirect_uris": [redirect_uri],
                "token_endpoint_auth_method": "none",
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "scope": "jarvis.read jarvis.maintenance",
            },
        )
        if registration.status_code != 201:
            raise RuntimeError("fixture OAuth client registration failed")
        client_id = registration.json()["client_id"]
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        authorization = client.get(
            base_url + "/authorize",
            params={
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": "native-systemd-fixture",
                "scope": "jarvis.read jarvis.maintenance",
                "resource": base_url + "/mcp",
            },
        )
        if authorization.status_code != 302:
            raise RuntimeError("fixture OAuth authorization did not redirect to login")
        login_url = urljoin(base_url, authorization.headers["location"])
        login_page = client.get(login_url)
        if login_page.status_code != 200:
            raise RuntimeError("fixture OAuth login page failed")
        request_id = parse_qs(urlsplit(login_url).query)["request_id"][0]
        login = client.post(base_url + "/oauth/login", data={"request_id": request_id, "password": password})
        if login.status_code != 303:
            raise RuntimeError("fixture OAuth login failed")
        code = parse_qs(urlsplit(login.headers["location"]).query)["code"][0]
        exchange = client.post(
            base_url + "/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "client_id": client_id,
                "code_verifier": verifier,
            },
        )
        if exchange.status_code != 200:
            raise RuntimeError("fixture OAuth authorization-code exchange failed")
        return exchange.json()["access_token"]


def _wait_for_mcp(base_url: str, unit: str, *, timeout: float = 20) -> None:
    httpx = _http_client_library()

    deadline = time.monotonic() + timeout
    last_http = "not_probed"
    while time.monotonic() < deadline:
        ready, last_http = _oauth_metadata_probe(base_url, httpx=httpx)
        if _systemctl("is-active", unit, check=False).stdout.strip() == "active" and ready:
            return
        time.sleep(0.1)
    unit_state = _safe_unit_state(unit)
    raise RuntimeError(f"OAuth metadata readiness timed out; unit[{unit_state}]; http[{last_http}]")


def _oauth_metadata_probe(base_url: str, *, httpx=None) -> tuple[bool, str]:
    """Check the standard protected-resource metadata contract without credentials."""
    httpx = httpx or _http_client_library()
    try:
        response = httpx.get(base_url + "/.well-known/oauth-protected-resource", timeout=1)
    except httpx.HTTPError as exc:
        return False, f"error={type(exc).__name__}"
    if response.status_code != 200:
        return False, f"status={response.status_code}"
    try:
        metadata = response.json()
    except ValueError:
        return False, "metadata=invalid_json"
    expected_issuer = base_url.rstrip("/") + "/"
    expected_resource = base_url.rstrip("/") + "/mcp"
    issuers = metadata.get("authorization_servers")
    if metadata.get("resource") != expected_resource or not isinstance(issuers, list) or expected_issuer not in issuers:
        return False, "metadata=unexpected_contract"
    return True, "status=200,metadata=valid"


def _safe_unit_state(unit: str) -> str:
    result = _systemctl("show", unit, check=False)
    if result.returncode:
        return "status=unavailable"
    safe_properties = {
        "LoadState",
        "ActiveState",
        "SubState",
        "Result",
        "ExecMainCode",
        "ExecMainStatus",
        "MainPID",
    }
    values = []
    for line in result.stdout.splitlines():
        key, separator, value = line.partition("=")
        if separator and key in safe_properties:
            values.append(f"{key}={value}")
    return ",".join(values) if values else "status=unknown"


def _assert_authenticated_ping(base_url: str, unit: str, token: str) -> None:
    try:
        result = _tool_call(base_url, token, "ping")
    except Exception as exc:
        raise RuntimeError(
            f"authenticated MCP ping failed ({type(exc).__name__}); unit[{_safe_unit_state(unit)}]"
        ) from None
    if result.get("status") != "ok":
        raise RuntimeError(f"authenticated MCP ping returned non-ok status; unit[{_safe_unit_state(unit)}]")


def _validate_runner() -> str:
    checkout = Path(__file__).resolve(strict=True).parents[2]
    workspace_value = os.environ.get("GITHUB_WORKSPACE", "")
    if (
        os.environ.get("GITHUB_ACTIONS") != "true"
        or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"
        or os.geteuid() != 0
        or not Path("/run/systemd/system").is_dir()
        or not Path(SYSTEMCTL).is_file()
        or not workspace_value
        or Path(workspace_value).resolve(strict=True) != checkout
        or Path.cwd().resolve(strict=True) != checkout
    ):
        raise RuntimeError("native fence fixture requires its fixed checkout on a GitHub-hosted systemd VM")
    owner_name = os.environ.get("SUDO_USER", "")
    owner = pwd.getpwnam(owner_name)
    if owner.pw_uid == 0:
        raise RuntimeError("native fixture requires the non-root hosted-runner account")
    return owner_name


def main() -> None:
    owner_name = _validate_runner()
    run_id = os.environ.get("GITHUB_RUN_ID", "")
    attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "")
    if not (run_id.isdigit() and attempt.isdigit()):
        raise RuntimeError("native fixture requires GitHub workflow run identity")
    suffix = f"{run_id}-{attempt}-{uuid.uuid4().hex[:8]}"
    unit = UNIT_PREFIX + suffix + ".service"
    unit_name = unit.removesuffix(".service")
    root = Path(tempfile.mkdtemp(prefix="jarvis-native-systemd-fence-"))
    root.chmod(0o755)
    user = pwd.getpwnam(owner_name)
    data_dir = root / "data"
    home = root / "home"
    worker_root = root / "worker"
    for path in (data_dir, home, worker_root):
        path.mkdir(mode=0o700)
        os.chown(path, user.pw_uid, user.pw_gid)
    port = _free_loopback_port()
    base_url = f"http://127.0.0.1:{port}"
    password = secrets.token_urlsafe(24)
    from jarvis_core.auth import hash_password

    env_file = root / "fixture.env"
    env_file.write_text(
        "\n".join(
            (
                f"JARVIS_OAUTH_PASSWORD_HASH='{hash_password(password)}'",
                f"JARVIS_DATA_DIR='{data_dir}'",
                f"JARVIS_DB_PATH='{data_dir / 'jarvis.db'}'",
                f"JARVIS_WORKER_ROOT='{worker_root}'",
                f"HOME='{home}'",
                "JARVIS_LOG_LEVEL=WARNING",
                "PYTHONUNBUFFERED=1",
                f"PYTHONPATH='{Path(__file__).resolve().parents[2] / 'src'}'",
                "",
            )
        )
    )
    env_file.chmod(0o600)
    unit_path = Path("/run/systemd/system") / unit
    unit_text = "\n".join(
        (
            "[Unit]",
            "Description=Disposable Jarvis native maintenance fence test",
            "After=network.target",
            "[Service]",
            "Type=simple",
            f"User={owner_name}",
            f"Group={user.pw_gid}",
            f"WorkingDirectory={Path(__file__).resolve().parents[2]}",
            f"EnvironmentFile={env_file}",
            f"ExecStart={sys.executable} -m jarvis_core.cli serve --host 127.0.0.1 --port {port} --data-dir {data_dir} --db-path {data_dir / 'jarvis.db'} --public-base-url {base_url} --auth-mode oauth",
            "Restart=no",
            "KillMode=control-group",
            "TimeoutStopSec=15",
            "[Install]",
            "WantedBy=multi-user.target",
            "",
        )
    )
    if unit_path.exists() or unit_path.is_symlink():
        shutil.rmtree(root)
        raise RuntimeError("unique native fixture systemd unit already exists")
    try:
        unit_fd = os.open(unit_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o644)
    except BaseException:
        shutil.rmtree(root)
        raise
    try:
        try:
            payload = unit_text.encode()
            while payload:
                written = os.write(unit_fd, payload)
                if written <= 0:
                    raise OSError("short write for native fixture unit")
                payload = payload[written:]
            os.fsync(unit_fd)
        except BaseException:
            unit_path.unlink(missing_ok=True)
            shutil.rmtree(root)
            raise
    finally:
        os.close(unit_fd)
    try:
        _systemctl("daemon-reload", unit_name)
        _systemctl("start", unit_name)
        _wait_for_mcp(base_url, unit_name)
        token = _operator_token(base_url, password)
        _assert_authenticated_ping(base_url, unit_name, token)
        normal = _tool_call(base_url, token, "get_maintenance_status")
        if normal.get("mode") != "normal":
            raise AssertionError("native runtime did not start with a normal maintenance gate")
        drained = _tool_call(base_url, token, "begin_maintenance", {"timeout_seconds": 10})
        generation = drained.get("generation")
        if (
            drained.get("mode") != "health_only"
            or not isinstance(generation, int)
            or drained.get("active") != 0
            or drained.get("active_tasks_known") is not True
            or drained.get("accepting_work") is not False
        ):
            raise AssertionError("native MCP drain did not return a closed zero-active fence")
        _systemctl("stop", unit_name)
        if _systemctl("is-active", unit_name, check=False).stdout.strip() == "active":
            raise AssertionError("native fixture unit remained active after stop")
        _systemctl("start", unit_name)
        _wait_for_mcp(base_url, unit_name)
        # The same token survives the isolated SQLite-backed OAuth store restart.
        _assert_authenticated_ping(base_url, unit_name, token)
        fenced = _tool_call(base_url, token, "get_maintenance_status")
        if (
            fenced.get("mode") != "health_only"
            or fenced.get("generation") != generation
            or fenced.get("active") != 0
            or fenced.get("active_tasks_known") is not True
            or fenced.get("accepting_work") is not False
        ):
            raise AssertionError("native maintenance fence did not survive the systemd stop/start")
        resumed = _tool_call(base_url, token, "resume_maintenance", {"generation": generation})
        if resumed.get("mode") != "normal" or resumed.get("generation", 0) <= generation:
            raise AssertionError("native maintenance fence did not resume with a newer generation")
        if resumed.get("outcome") != "committed" or resumed.get("manual_recovery_required") is not False:
            raise AssertionError("native runtime did not report a committed normal resume")
        _assert_authenticated_ping(base_url, unit_name, token)
        print(
            json.dumps(
                {
                    "result": "passed",
                    "native_runtime_fence": True,
                    "systemd_unit": unit_name,
                    "fence_generation": generation,
                    "resumed_generation": resumed["generation"],
                    "sqlite_scope": "temporary fixture only",
                    "oauth_scope": "ephemeral fixture only",
                    "offline_bundle_tested_here": False,
                    "production_apply": False,
                },
                sort_keys=True,
            )
        )
    finally:
        _systemctl("stop", unit_name, check=False)
        if unit_path.exists() and unit_path.is_file() and not unit_path.is_symlink():
            unit_path.unlink()
        _systemctl("daemon-reload", unit_name)
        for _ in range(50):
            if _systemctl("is-active", unit_name, check=False).stdout.strip() != "active":
                break
            time.sleep(0.1)
        if _systemctl("is-active", unit_name, check=False).stdout.strip() == "active":
            raise RuntimeError("fixture service could not be stopped for cleanup")
        shutil.rmtree(root)


if __name__ == "__main__":
    main()
