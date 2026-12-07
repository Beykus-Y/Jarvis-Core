#!/usr/bin/env python3
"""Initial bootstrap installer for transitioning legacy Jarvis Core (c00413a, v4 DB)
to the maintenance-gated Core (v5 DB) + independent auto-updater runtime.

Safety guarantees:
- Preserves /etc/jarvis-core/jarvis.env, /etc/jarvis-worker/worker.env,
  /var/lib/jarvis-core/secrets.key, OAuth clients/tokens, webhook subscriptions,
  and task/agent_task history.
- Stops legacy services and verifies exit before creating an online SQLite backup.
- Initializes maintenance.sqlite3 in health_only mode BEFORE starting the new Core,
  so zero new writes occur until health checks pass.
- Automatically rolls back symlink + DB + secrets.key if health checks fail before
  maintenance is resumed.
"""

from __future__ import annotations

import argparse
import asyncio
import grp
import hashlib
import http.client
import json
import os
import pwd
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SYSTEM_UNITS = (
    "jarvis-core.service",
    "jarvis-core-supervisor.service",
    "jarvis-core-worker.service",
)
STOP_ORDER = (
    "jarvis-core-worker.service",
    "jarvis-core-supervisor.service",
    "jarvis-core.service",
)
START_ORDER = (
    "jarvis-core-worker.service",
    "jarvis-core-supervisor.service",
    "jarvis-core.service",
)
UPDATER_CONTROL_GROUP = "jarvis-control"
CORE_USER = "jarvis-core"
WORKER_USER = "jarvis-exec"


class BootstrapError(RuntimeError):
    """Raised when a bootstrap preflight, migration, or health check fails."""


@dataclass(frozen=True)
class BootstrapPaths:
    release_root: Path = Path("/opt/jarvis-core-releases")
    current_link: Path = Path("/opt/jarvis-core-current")
    updater_release_root: Path = Path("/opt/jarvis-core-updater/releases")
    updater_current_link: Path = Path("/opt/jarvis-core-updater/current")
    data_dir: Path = Path("/var/lib/jarvis-core")
    env_file: Path = Path("/etc/jarvis-core/jarvis.env")
    worker_env_file: Path = Path("/etc/jarvis-worker/worker.env")
    updater_config_dir: Path = Path("/etc/jarvis-core-updater")
    updater_state_root: Path = Path("/var/lib/jarvis-core-updater")
    backup_root: Path = Path("/var/backups/jarvis-core-updater")
    systemd_dir: Path = Path("/etc/systemd/system")

    @property
    def database(self) -> Path:
        return self.data_dir / "jarvis.db"

    @property
    def secrets_key(self) -> Path:
        return self.data_dir / "secrets.key"

    @property
    def maintenance_db(self) -> Path:
        return self.data_dir / "maintenance.sqlite3"

    @property
    def update_requests_dir(self) -> Path:
        return self.data_dir / "update-requests"

    @property
    def update_outbox_dir(self) -> Path:
        return self.updater_state_root / "update-outbox"

    @property
    def maintenance_token_file(self) -> Path:
        return self.updater_config_dir / "maintenance-token"

    @property
    def github_token_file(self) -> Path:
        return self.updater_config_dir / "github-read-token"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        values[key] = value
    return values


def backup_sqlite(source: Path, destination: Path) -> None:
    """Create a consistent SQLite snapshot using the online backup API."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(f"file:{source}?mode=ro", uri=True, timeout=30.0)
    dst = sqlite3.connect(destination, timeout=30.0)
    try:
        src.backup(dst)
        dst.commit()
        check = dst.execute("PRAGMA integrity_check").fetchone()
        if not check or check[0] != "ok":
            raise BootstrapError(f"SQLite backup integrity_check failed: {check}")
    finally:
        dst.close()
        src.close()
    os.chmod(destination, 0o600)


def restore_sqlite(backup_file: Path, target: Path, *, uid: int | None = None, gid: int | None = None) -> None:
    """Atomically restore a SQLite DB snapshot and remove stale WAL/SHM sidecars."""
    tmp_path = target.parent / f".restore-{os.getpid()}.db"
    try:
        shutil.copy2(backup_file, tmp_path)
        os.chmod(tmp_path, 0o600)
        if uid is not None and gid is not None:
            os.chown(tmp_path, uid, gid)
        os.replace(tmp_path, target)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
    for suffix in ("-wal", "-shm"):
        sidecar = Path(str(target) + suffix)
        if sidecar.exists():
            sidecar.unlink()


def safe_extract_tar_zst(archive_path: Path, dest_dir: Path, *, expected_prefix: str) -> Path:
    """Safely unpack a .tar.zst archive rejecting symlinks, devices, and path traversal."""
    zstd_bin = shutil.which("zstd")
    if not zstd_bin:
        raise BootstrapError("zstd binary is required to extract release archives (install with: apt-get install zstd)")
    dest_dir.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen(
        [zstd_bin, "-dc", str(archive_path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdout is not None
    try:
        with tarfile.open(fileobj=proc.stdout, mode="r|") as tar:
            for member in tar:
                if not (member.isdir() or member.isfile()):
                    raise BootstrapError(f"Refusing unsafe tar member (link/device): {member.name}")
                parts = Path(member.name).parts
                if not parts or parts[0] != expected_prefix or ".." in parts or member.name.startswith("/"):
                    raise BootstrapError(f"Refusing tar member outside '{expected_prefix}': {member.name}")
                rel = Path(*parts[1:]) if len(parts) > 1 else Path(".")
                target = dest_dir / rel
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    os.chmod(target, member.mode & 0o755)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    src_file = tar.extractfile(member)
                    if src_file is None:
                        raise BootstrapError(f"Unable to extract member: {member.name}")
                    with src_file, target.open("wb") as out_file:
                        shutil.copyfileobj(src_file, out_file)
                    os.chmod(target, 0o755 if (member.mode & 0o111) else 0o644)
    finally:
        proc.stdout.close()
        stderr = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
        if proc.stderr:
            proc.stderr.close()
        rc = proc.wait()
        if rc != 0:
            raise BootstrapError(f"zstd decompression failed (exit {rc}): {stderr.strip()}")
    return dest_dir


def atomic_symlink(target: Path, link_path: Path) -> None:
    tmp_link = link_path.parent / f".{link_path.name}.tmp.{os.getpid()}"
    try:
        if tmp_link.exists() or tmp_link.is_symlink():
            tmp_link.unlink()
        os.symlink(str(target), str(tmp_link))
        os.replace(str(tmp_link), str(link_path))
    finally:
        if tmp_link.is_symlink():
            tmp_link.unlink(missing_ok=True)


def write_secret_file(
    path: Path,
    content: str,
    *,
    mode: int = 0o400,
    gid: int | None = None,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".secret-", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            if gid is not None and os.geteuid() == 0:
                os.fchown(handle.fileno(), 0, gid)
            os.fchmod(handle.fileno(), mode)
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    finally:
        tmp_path.unlink(missing_ok=True)


def ensure_supplementary_group_in_unit(unit_path: Path, group_name: str = UPDATER_CONTROL_GROUP) -> bool:
    """Ensure jarvis-core.service includes jarvis-control in SupplementaryGroups without clobbering customizations."""
    if not unit_path.is_file():
        return False
    text = unit_path.read_text(encoding="utf-8")
    lines = text.splitlines()
    changed = False
    found_supp = False
    new_lines: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("SupplementaryGroups="):
            found_supp = True
            groups = stripped.split("=", 1)[1].split()
            if group_name not in groups:
                groups.append(group_name)
                new_lines.append("SupplementaryGroups=" + " ".join(groups))
                changed = True
            else:
                new_lines.append(line)
        else:
            new_lines.append(line)
    if not found_supp:
        inserted = False
        final_lines: list[str] = []
        for line in new_lines:
            final_lines.append(line)
            if not inserted and line.strip().startswith("Group="):
                final_lines.append(f"SupplementaryGroups={group_name}")
                inserted = True
                changed = True
        new_lines = final_lines
    if changed:
        unit_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    return changed


def install_updater_systemd_units(systemd_dir: Path, updater_current_link: Path, update_requests_dir: Path) -> None:
    systemd_dir.mkdir(parents=True, exist_ok=True)
    service_text = (
        "[Unit]\n"
        "Description=Jarvis Core independent auto-updater\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n\n"
        "[Service]\n"
        "Type=oneshot\n"
        "User=root\n"
        "Group=root\n"
        f"WorkingDirectory={updater_current_link}\n"
        "Environment=PYTHONDONTWRITEBYTECODE=1\n"
        f"ExecStart={updater_current_link}/.venv/bin/python -m deploy.updater.auto_updater\n"
        "TimeoutStartSec=600\n"
        "StandardOutput=journal\n"
        "StandardError=journal\n"
    )
    path_text = (
        "[Unit]\n"
        "Description=Watch for owner-confirmed Jarvis Core update requests\n\n"
        "[Path]\n"
        f"DirectoryNotEmpty={update_requests_dir}\n"
        "Unit=jarvis-core-updater.service\n\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )
    timer_text = (
        "[Unit]\n"
        "Description=Periodic check for queued Jarvis Core update requests\n\n"
        "[Timer]\n"
        "OnBootSec=1min\n"
        "OnUnitActiveSec=1min\n"
        "Unit=jarvis-core-updater.service\n\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )
    (systemd_dir / "jarvis-core-updater.service").write_text(service_text, encoding="utf-8")
    (systemd_dir / "jarvis-core-updater.path").write_text(path_text, encoding="utf-8")
    (systemd_dir / "jarvis-core-updater.timer").write_text(timer_text, encoding="utf-8")
    for name in ("jarvis-core-updater.service", "jarvis-core-updater.path", "jarvis-core-updater.timer"):
        os.chmod(systemd_dir / name, 0o644)


def _rmtree_force(path: Path) -> None:
    """Remove a directory tree even if a previous attempt left read-only files/dirs."""
    if not path.exists() and not path.is_symlink():
        return
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
        return

    def _on_error(func: Callable[..., Any], target: str, _exc_info: Any) -> None:
        with suppress(OSError):
            os.chmod(target, 0o700)
        func(target)

    shutil.rmtree(path, onerror=_on_error)


def _mcp_call_official_sync(
    *,
    host: str,
    port: int,
    token: str | None,
    tool_name: str,
    arguments: dict[str, Any],
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Call a local MCP tool using the official MCP 2.3.0 Python SDK Client."""
    import httpx2
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    async def _run_call() -> dict[str, Any]:
        url = f"http://{host}:{port}/mcp"
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        async with (
            httpx2.AsyncClient(headers=headers, timeout=timeout) as http_client,
            streamable_http_client(url, http_client=http_client) as streams,
            ClientSession(streams[0], streams[1], read_timeout_seconds=timeout) as session,
        ):
            await session.discover()
            result = await session.call_tool(tool_name, arguments)
            if getattr(result, "is_error", False):
                raise BootstrapError(f"MCP tool {tool_name} returned error: {result}")
            structured = getattr(result, "structured_content", None)
            if isinstance(structured, dict):
                return structured
            content = getattr(result, "content", None) or []
            for item in content:
                text = getattr(item, "text", None)
                if isinstance(text, str):
                    return json.loads(text)
            raise BootstrapError(f"MCP tool {tool_name} returned no structured or JSON content")

    try:
        return asyncio.run(_run_call())
    except BootstrapError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise BootstrapError(f"MCP tool {tool_name} failed: {exc}") from exc


def _mcp_call(
    *,
    host: str,
    port: int,
    token: str | None,
    tool_name: str,
    arguments: dict[str, Any],
    timeout: float = 15.0,
    mcp_python: Path | None = None,
) -> dict[str, Any]:
    """Call a local MCP tool via the official MCP 2.3.0 Client.

    If the current interpreter does not have the ``mcp`` SDK installed (for example
    when ``bootstrap_install.py`` is executed under system ``/usr/bin/python3.10``),
    delegates to ``mcp_python`` (the newly installed updater venv) over stdin/stdout
    so the bearer token is never passed via argv or logged.
    """
    try:
        import mcp  # noqa: F401
    except ImportError:
        if mcp_python is None or not mcp_python.is_file():
            raise BootstrapError("Official mcp SDK is unavailable for local MCP health check") from None
        payload = json.dumps(
            {
                "host": host,
                "port": port,
                "token": token,
                "tool_name": tool_name,
                "arguments": arguments,
                "timeout": timeout,
            }
        )
        proc = subprocess.run(
            [str(mcp_python), "-m", "deploy.updater.bootstrap_install", "--mcp-call-stdin"],
            input=payload,
            capture_output=True,
            text=True,
            timeout=max(20.0, timeout + 10.0),
            check=False,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout).strip()
            raise BootstrapError(err or f"MCP helper exited with code {proc.returncode}") from None
        return json.loads(proc.stdout)
    return _mcp_call_official_sync(
        host=host,
        port=port,
        token=token,
        tool_name=tool_name,
        arguments=arguments,
        timeout=timeout,
    )


def _check_oauth_metadata(host: str, port: int, timeout: float = 5.0) -> bool:
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.request("GET", "/.well-known/oauth-authorization-server")
        resp = conn.getresponse()
        body = resp.read()
        return resp.status == 200 and b"authorization_endpoint" in body
    except OSError:
        return False
    finally:
        conn.close()


def wait_for_health_fenced(
    *,
    host: str,
    port: int,
    token: str | None,
    expected_generation: int,
    oauth_enabled: bool,
    timeout_seconds: float = 30.0,
    mcp_python: Path | None = None,
) -> dict[str, Any]:
    """Poll local MCP until ping + get_maintenance_status confirm fenced health_only readiness."""
    deadline = time.monotonic() + timeout_seconds
    last_error = "timeout"
    while time.monotonic() < deadline:
        try:
            if oauth_enabled and not _check_oauth_metadata(host, port):
                last_error = "OAuth metadata endpoint not ready"
                time.sleep(0.5)
                continue
            ping_res = _mcp_call(
                host=host,
                port=port,
                token=token,
                tool_name="ping",
                arguments={},
                mcp_python=mcp_python,
            )
            if ping_res.get("status") != "ok":
                last_error = f"ping returned unexpected payload: {ping_res}"
                time.sleep(0.5)
                continue
            maint = _mcp_call(
                host=host,
                port=port,
                token=token,
                tool_name="get_maintenance_status",
                arguments={},
                mcp_python=mcp_python,
            )
            if maint.get("mode") != "health_only" or maint.get("generation") != expected_generation:
                last_error = f"unexpected maintenance state: {maint}"
                time.sleep(0.5)
                continue
            if maint.get("active") != 0:
                last_error = f"active work is non-zero under health_only: {maint}"
                time.sleep(0.5)
                continue
            return {"ping": ping_res, "maintenance": maint}
        except Exception as exc:  # noqa: BLE001
            last_error = str(exc)
            time.sleep(0.5)
    raise BootstrapError(f"Health check under health_only failed after {timeout_seconds}s: {last_error}")


def install_updater_runtime_bundle(
    updater_bundle: Path,
    dest_release_dir: Path,
    *,
    system_python: Path = Path("/usr/bin/python3.10"),
) -> Path:
    """Extract and build the independent updater venv offline from its embedded wheelhouse."""
    if not system_python.is_file() or not os.access(system_python, os.X_OK):
        raise BootstrapError(f"Required Python 3.10 interpreter not found at {system_python}")
    if dest_release_dir.exists() or dest_release_dir.is_symlink():
        _rmtree_force(dest_release_dir)
    safe_extract_tar_zst(updater_bundle, dest_release_dir, expected_prefix="updater")
    meta_path = dest_release_dir / "updater-runtime.json"
    if not meta_path.is_file():
        raise BootstrapError("updater bundle is missing updater-runtime.json")
    metadata = json.loads(meta_path.read_text(encoding="utf-8"))
    venv = dest_release_dir / ".venv"
    subprocess.run([str(system_python), "-m", "venv", "--copies", str(venv)], check=True, timeout=60)
    updater_python = venv / "bin/python"
    wheelhouse = dest_release_dir / "wheelhouse"
    for req_name in ("runtime-requirements.txt", "app-wheel-requirements.txt"):
        subprocess.run(
            [
                str(updater_python),
                "-m",
                "pip",
                "install",
                "--no-index",
                "--no-compile",
                "--find-links",
                str(wheelhouse),
                "--require-hashes",
                "--no-deps",
                "-r",
                str(wheelhouse / req_name),
            ],
            check=True,
            timeout=180,
        )
    subprocess.run([str(updater_python), "-m", "pip", "check"], check=True, timeout=60)
    site_packages = venv / "lib/python3.10/site-packages/deploy/updater"
    site_packages.mkdir(parents=True, exist_ok=True)
    for rel_path in metadata.get("updater_sources", {}):
        src = dest_release_dir / rel_path
        if not src.is_file():
            raise BootstrapError(f"updater bundle missing source file {rel_path}")
        shutil.copyfile(src, site_packages / src.name)
    (site_packages.parent / "__init__.py").touch()
    (site_packages / "__init__.py").touch()
    cli_path = venv / "bin/jarvis-core-update"
    cli_path.write_text(
        f'#!/bin/sh\nset -eu\nexec {updater_python} -m deploy.updater.update_runner "$@"\n',
        encoding="utf-8",
    )
    cli_path.chmod(0o755)
    return dest_release_dir


def _run_as_user(
    cmd: Sequence[str],
    *,
    user: str | None,
    env: dict[str, str] | None = None,
    timeout: int = 60,
) -> subprocess.CompletedProcess[str]:
    full_cmd = list(cmd)
    if user and os.geteuid() == 0:
        full_cmd = ["sudo", "-u", user, "-E", *full_cmd]
    return subprocess.run(
        full_cmd,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=True,
    )


def _systemctl(args: Sequence[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["/usr/bin/systemctl", *args],
        capture_output=True,
        text=True,
        timeout=60,
        check=check,
    )


def _wait_units_inactive(units: Sequence[str], timeout_seconds: float = 30.0) -> None:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        all_down = True
        for unit in units:
            res = _systemctl(["is-active", unit], check=False)
            state = res.stdout.strip()
            if state not in {"inactive", "failed", "unknown", ""}:
                all_down = False
                break
        if all_down:
            return
        time.sleep(0.25)
    raise BootstrapError(f"Units did not become inactive within {timeout_seconds}s: {units}")


def run_bootstrap(
    *,
    app_bundle: Path,
    updater_bundle: Path,
    commit: str,
    expected_app_sha256: str | None = None,
    expected_updater_sha256: str | None = None,
    github_token_source: Path | None = None,
    paths: BootstrapPaths | None = None,
    system_python: Path = Path("/usr/bin/python3.10"),
    host: str = "127.0.0.1",
    port: int = 8765,
    manage_systemd: bool = True,
    core_user: str | None = CORE_USER,
    health_hook: Callable[[str | None, int], dict[str, Any]] | None = None,
    resume_hook: Callable[[str | None, int], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Execute full bootstrap installation from legacy c00413a with automatic rollback on failure."""
    paths = paths or BootstrapPaths()
    if len(commit) != 40 or any(c not in "0123456789abcdef" for c in commit):
        raise BootstrapError("commit must be a 40-char lowercase hex SHA")
    if not app_bundle.is_file():
        raise BootstrapError(f"App bundle not found: {app_bundle}")
    if not updater_bundle.is_file():
        raise BootstrapError(f"Updater bundle not found: {updater_bundle}")

    actual_app_sha = sha256_file(app_bundle)
    if expected_app_sha256 and actual_app_sha != expected_app_sha256:
        raise BootstrapError(f"App bundle SHA-256 mismatch: expected {expected_app_sha256}, got {actual_app_sha}")
    actual_updater_sha = sha256_file(updater_bundle)
    if expected_updater_sha256 and actual_updater_sha != expected_updater_sha256:
        raise BootstrapError(
            f"Updater bundle SHA-256 mismatch: expected {expected_updater_sha256}, got {actual_updater_sha}"
        )

    if not paths.database.is_file():
        raise BootstrapError(f"Existing database not found at {paths.database}")
    if not paths.secrets_key.is_file():
        raise BootstrapError(f"Existing secrets.key not found at {paths.secrets_key}")

    env_values = parse_env_file(paths.env_file)
    oauth_enabled = env_values.get("JARVIS_AUTH_MODE", "oauth").lower() == "oauth"
    previous_release = os.readlink(paths.current_link) if paths.current_link.is_symlink() else None

    core_uid: int | None = None
    core_gid: int | None = None
    control_gid: int | None = None
    if os.geteuid() == 0 and core_user:
        pw = pwd.getpwnam(core_user)
        core_uid, core_gid = pw.pw_uid, pw.pw_gid
        if manage_systemd:
            try:
                control_gid = grp.getgrnam(UPDATER_CONTROL_GROUP).gr_gid
            except KeyError:
                subprocess.run(["groupadd", "--system", UPDATER_CONTROL_GROUP], check=True)
                control_gid = grp.getgrnam(UPDATER_CONTROL_GROUP).gr_gid
            subprocess.run(["usermod", "-aG", UPDATER_CONTROL_GROUP, core_user], check=True)

    # 1. Stop legacy services before backup so SQLite is completely idle.
    if manage_systemd:
        for unit in STOP_ORDER:
            _systemctl(["stop", unit], check=False)
        _wait_units_inactive(STOP_ORDER)

    # 2. Create verified backup of DB + secrets.key + env files + previous release link.
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_dir = paths.backup_root / f"bootstrap-{stamp}-{os.getpid()}"
    backup_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(backup_dir, 0o700)
    backup_db = backup_dir / "jarvis.db"
    backup_key = backup_dir / "secrets.key"
    backup_sqlite(paths.database, backup_db)
    shutil.copy2(paths.secrets_key, backup_key)
    os.chmod(backup_key, 0o600)
    if paths.env_file.is_file():
        shutil.copy2(paths.env_file, backup_dir / "jarvis.env")
        os.chmod(backup_dir / "jarvis.env", 0o600)
    if paths.worker_env_file.is_file():
        shutil.copy2(paths.worker_env_file, backup_dir / "worker.env")
        os.chmod(backup_dir / "worker.env", 0o600)
    if previous_release:
        (backup_dir / "previous-release.txt").write_text(previous_release + "\n", encoding="utf-8")

    # 3. Extract immutable app release and updater runtime.
    new_app_dir = paths.release_root / commit
    if new_app_dir.exists() or new_app_dir.is_symlink():
        _rmtree_force(new_app_dir)
    safe_extract_tar_zst(app_bundle, new_app_dir, expected_prefix="release")
    app_cli = new_app_dir / ".venv/bin/jarvis-core"
    if not app_cli.is_file():
        raise BootstrapError(f"Extracted app bundle missing CLI: {app_cli}")

    new_updater_dir = paths.updater_release_root / commit
    install_updater_runtime_bundle(updater_bundle, new_updater_dir, system_python=system_python)
    atomic_symlink(new_updater_dir, paths.updater_current_link)

    # 4. Prepare updater directories with strict permissions.
    # /etc/jarvis-core-updater is 0750 root:jarvis-control so jarvis-core can read
    # ONLY github-read-token (0440 root:jarvis-control), while maintenance-token
    # remains 0400 root:root and jarvis-exec has zero access to either.
    paths.updater_config_dir.mkdir(parents=True, exist_ok=True)
    if control_gid is not None and os.geteuid() == 0:
        os.chown(paths.updater_config_dir, 0, control_gid)
        os.chmod(paths.updater_config_dir, 0o750)
    else:
        os.chmod(paths.updater_config_dir, 0o750)
    if github_token_source is not None:
        if not github_token_source.is_file() or github_token_source.is_symlink():
            raise BootstrapError("Provided GitHub token source file is invalid")
        gh_token = github_token_source.read_text(encoding="utf-8").strip()
        if not gh_token:
            raise BootstrapError("Provided GitHub token source file is empty")
        write_secret_file(paths.github_token_file, gh_token + "\n", mode=0o440, gid=control_gid)
    paths.updater_state_root.mkdir(parents=True, exist_ok=True)
    os.chmod(paths.updater_state_root, 0o755)
    paths.update_outbox_dir.mkdir(parents=True, exist_ok=True)
    if control_gid is not None and os.geteuid() == 0:
        os.chown(paths.update_outbox_dir, 0, control_gid)
        os.chmod(paths.update_outbox_dir, 0o750)
    else:
        os.chmod(paths.update_outbox_dir, 0o750)
    (paths.updater_state_root / "state").mkdir(parents=True, exist_ok=True)
    os.chmod(paths.updater_state_root / "state", 0o700)
    (paths.updater_state_root / "apply-journal").mkdir(parents=True, exist_ok=True)
    os.chmod(paths.updater_state_root / "apply-journal", 0o700)
    paths.update_requests_dir.mkdir(parents=True, exist_ok=True)
    if core_uid is not None and core_gid is not None and os.geteuid() == 0:
        os.chown(paths.update_requests_dir, core_uid, core_gid)
    os.chmod(paths.update_requests_dir, 0o700)

    had_maintenance_before = paths.maintenance_db.exists()
    switched = False
    resumed = False

    def _rollback(reason: str) -> None:
        if manage_systemd:
            for unit in STOP_ORDER:
                _systemctl(["stop", unit], check=False)
            _wait_units_inactive(STOP_ORDER, timeout_seconds=20.0)
        if switched and previous_release:
            atomic_symlink(Path(previous_release), paths.current_link)
        restore_sqlite(backup_db, paths.database, uid=core_uid, gid=core_gid)
        shutil.copy2(backup_key, paths.secrets_key)
        os.chmod(paths.secrets_key, 0o600)
        if core_uid is not None and core_gid is not None and os.geteuid() == 0:
            os.chown(paths.secrets_key, core_uid, core_gid)
        if not had_maintenance_before:
            for suffix in ("", ".initialized", ".init-lock", "-wal", "-shm"):
                p = Path(str(paths.maintenance_db) + suffix)
                if p.exists():
                    p.unlink()
        if manage_systemd and previous_release:
            _systemctl(["daemon-reload"], check=False)
            for unit in START_ORDER:
                _systemctl(["start", unit], check=False)
        raise BootstrapError(f"Bootstrap failed and rolled back cleanly: {reason}")

    try:
        # 5. Migrate SQLite v4 -> v5 as jarvis-core.
        run_env = os.environ.copy()
        run_env.update(env_values)
        run_env["PYTHONDONTWRITEBYTECODE"] = "1"
        _run_as_user(
            [str(app_cli), "init-db", "--data-dir", str(paths.data_dir)],
            user=core_user,
            env=run_env,
        )
        conn = sqlite3.connect(f"file:{paths.database}?mode=ro", uri=True)
        try:
            schema_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            conn.close()
        if schema_version != 5 or integrity != "ok":
            raise BootstrapError(f"Post-migration check failed: version={schema_version}, integrity={integrity}")

        # 6. Provision local jarvis.maintenance OAuth token for the independent updater.
        token_proc = _run_as_user(
            [str(app_cli), "provision-maintenance-token", "--data-dir", str(paths.data_dir)],
            user=core_user,
            env=run_env,
        )
        maint_token = token_proc.stdout.strip()
        if not maint_token:
            raise BootstrapError("provision-maintenance-token returned empty output")
        write_secret_file(paths.maintenance_token_file, maint_token + "\n", mode=0o400)

        # 7. Initialize maintenance gate in health_only mode BEFORE starting the new Core.
        # Services are already confirmed stopped above, so clear any stale fence sidecar
        # left by an interrupted earlier attempt before initializing fresh health_only state.
        for suffix in ("", ".initialized", ".init-lock", "-wal", "-shm"):
            stale = Path(str(paths.maintenance_db) + suffix)
            if stale.exists():
                stale.unlink()
        init_maint_proc = _run_as_user(
            [str(app_cli), "init-maintenance", "--data-dir", str(paths.data_dir), "--mode", "health_only"],
            user=core_user,
            env=run_env,
        )
        maint_state = json.loads(init_maint_proc.stdout)
        expected_generation = int(maint_state["generation"])
        if maint_state.get("mode") != "health_only":
            raise BootstrapError(f"Expected maintenance gate in health_only, got {maint_state}")

        # 8. Atomic release switch + systemd unit updates + start.
        atomic_symlink(new_app_dir, paths.current_link)
        switched = True
        if manage_systemd:
            ensure_supplementary_group_in_unit(paths.systemd_dir / "jarvis-core.service", UPDATER_CONTROL_GROUP)
            install_updater_systemd_units(paths.systemd_dir, paths.updater_current_link, paths.update_requests_dir)
            _systemctl(["daemon-reload"])
            for unit in START_ORDER:
                _systemctl(["start", unit])

        # 9. Verify health while fenced in health_only.
        updater_python = paths.updater_current_link / ".venv/bin/python"
        if health_hook is not None:
            health = health_hook(maint_token, expected_generation)
        else:
            health = wait_for_health_fenced(
                host=host,
                port=port,
                token=maint_token if oauth_enabled else None,
                expected_generation=expected_generation,
                oauth_enabled=oauth_enabled,
                mcp_python=updater_python,
            )

        # 10. Resume normal operation and enable the independent updater watcher.
        if resume_hook is not None:
            resume_result = resume_hook(maint_token, expected_generation)
        else:
            resume_result = _mcp_call(
                host=host,
                port=port,
                token=maint_token if oauth_enabled else None,
                tool_name="resume_maintenance",
                arguments={"generation": expected_generation},
                mcp_python=updater_python,
            )
        resumed = True
        if manage_systemd:
            _systemctl(["enable", "--now", "jarvis-core-updater.path"])
            _systemctl(["enable", "--now", "jarvis-core-updater.timer"])

        return {
            "status": "succeeded",
            "commit": commit,
            "app_release": str(new_app_dir),
            "updater_release": str(new_updater_dir),
            "backup_dir": str(backup_dir),
            "previous_release": previous_release,
            "schema_version": schema_version,
            "health": health,
            "resume": resume_result,
        }
    except Exception as exc:
        if not resumed:
            _rollback(str(exc))
        raise


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="jarvis-core-bootstrap",
        description="Safely install Jarvis Core v5 + independent auto-updater over legacy c00413a.",
    )
    parser.add_argument("--mcp-call-stdin", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--app-bundle", type=Path, default=None)
    parser.add_argument("--updater-bundle", type=Path, default=None)
    parser.add_argument("--commit", default=None)
    parser.add_argument("--app-sha256", default=None)
    parser.add_argument("--updater-sha256", default=None)
    parser.add_argument(
        "--github-token-file",
        type=Path,
        default=None,
        help="Optional root-readable file containing active gh auth token for private repo access",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args(argv)
    if args.mcp_call_stdin:
        try:
            req = json.loads(sys.stdin.read())
            res = _mcp_call_official_sync(
                host=str(req["host"]),
                port=int(req["port"]),
                token=req.get("token"),
                tool_name=str(req["tool_name"]),
                arguments=dict(req.get("arguments") or {}),
                timeout=float(req.get("timeout", 15.0)),
            )
        except Exception as exc:  # noqa: BLE001
            print(str(exc), file=sys.stderr)
            return 1
        print(json.dumps(res, sort_keys=True))
        return 0
    if not args.app_bundle or not args.updater_bundle or not args.commit:
        parser.error("--app-bundle, --updater-bundle, and --commit are required")
    if os.geteuid() != 0:
        print("ERROR: bootstrap installer must be run as root (use sudo).", file=sys.stderr)
        return 1
    try:
        result = run_bootstrap(
            app_bundle=args.app_bundle,
            updater_bundle=args.updater_bundle,
            commit=args.commit,
            expected_app_sha256=args.app_sha256,
            expected_updater_sha256=args.updater_sha256,
            github_token_source=args.github_token_file,
            host=args.host,
            port=args.port,
        )
    except BootstrapError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
