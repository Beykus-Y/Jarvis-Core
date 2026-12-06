#!/usr/bin/env python3
"""Independent root-owned auto-updater daemon for Jarvis Core.

Runs from /opt/jarvis-core-updater/current/.venv (completely separate from the
application release). Triggered by jarvis-core-updater.path whenever an
owner-confirmed update request appears in /var/lib/jarvis-core/update-requests.
"""

from __future__ import annotations

import argparse
import fcntl
import grp
import http.client
import json
import logging
import os
import pwd
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

if __package__:
    from .bootstrap_install import (
        CORE_USER,
        START_ORDER,
        STOP_ORDER,
        UPDATER_CONTROL_GROUP,
        BootstrapPaths,
        _mcp_call,
        _run_as_user,
        _systemctl,
        _wait_units_inactive,
        atomic_symlink,
        backup_sqlite,
        install_updater_runtime_bundle,
        parse_env_file,
        restore_sqlite,
        safe_extract_tar_zst,
        sha256_file,
        wait_for_health_fenced,
    )
    from .update_event_bridge import DurableOutcomeOutbox, TerminalOutcome
else:
    from bootstrap_install import (  # type: ignore[no-redef]
        CORE_USER,
        START_ORDER,
        STOP_ORDER,
        UPDATER_CONTROL_GROUP,
        BootstrapPaths,
        _mcp_call,
        _run_as_user,
        _systemctl,
        _wait_units_inactive,
        atomic_symlink,
        backup_sqlite,
        install_updater_runtime_bundle,
        parse_env_file,
        restore_sqlite,
        safe_extract_tar_zst,
        sha256_file,
        wait_for_health_fenced,
    )
    from update_event_bridge import DurableOutcomeOutbox, TerminalOutcome  # type: ignore[no-redef]

logger = logging.getLogger("jarvis_core_auto_updater")

REPOSITORY = "Beykus-Y/Jarvis-Core"
ALLOWED_DOWNLOAD_HOSTS = frozenset(
    {
        "github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
    }
)
UPDATE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{7,95}$")
COMMIT_RE = re.compile(r"^[a-f0-9]{40}$")
SHA256_RE = re.compile(r"^[a-f0-9]{64}$")
TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
MAX_REQUEST_BYTES = 16 * 1024
MAX_BUNDLE_BYTES = 2 * 1024**3


class AutoUpdateError(RuntimeError):
    """Raised when an auto-update request cannot be verified or applied."""


def _utc_now_canonical() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _parse_iso(value: str) -> datetime:
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    return datetime.fromisoformat(value).astimezone(timezone.utc)


def _read_github_token(token_file: Path | None) -> str | None:
    if token_file is None or not token_file.is_file() or token_file.is_symlink():
        return None
    try:
        token = token_file.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return token or None


def download_release_asset(
    *,
    tag: str,
    asset_name: str,
    dest_path: Path,
    timeout: float = 120.0,
    max_bytes: int = MAX_BUNDLE_BYTES,
    token_file: Path | None = None,
    gh_bin: str | None = None,
) -> Path:
    """Download one release asset from Beykus-Y/Jarvis-Core.

    Prefers GitHub CLI (``gh release download``) so private repositories work
    with existing ``gh`` auth or ``/etc/jarvis-core-updater/github-read-token``.
    """
    if not TAG_RE.fullmatch(tag):
        raise AutoUpdateError(f"Invalid release tag: {tag}")
    if "/" in asset_name or "\\" in asset_name or ".." in asset_name:
        raise AutoUpdateError(f"Invalid asset name: {asset_name}")

    resolved_gh = gh_bin if gh_bin is not None else shutil.which("gh")
    if resolved_gh:
        env = os.environ.copy()
        token = _read_github_token(token_file)
        if token:
            env["GH_TOKEN"] = token
        env.setdefault("GH_PROMPT_DISABLED", "1")
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="jarvis-gh-dl-", dir=dest_path.parent) as tmp_dl:
            try:
                proc = subprocess.run(
                    [
                        resolved_gh,
                        "release",
                        "download",
                        tag,
                        "--repo",
                        REPOSITORY,
                        "--pattern",
                        asset_name,
                        "--dir",
                        tmp_dl,
                    ],
                    env=env,
                    capture_output=True,
                    timeout=timeout,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise AutoUpdateError(f"gh release download timed out or failed for {asset_name}") from exc
            if proc.returncode != 0:
                stderr = proc.stderr.decode("utf-8", errors="replace").strip().lower()
                if any(hint in stderr for hint in ("not logged into", "authentication", "401", "403", "404")):
                    raise AutoUpdateError(
                        "GitHub CLI (gh) is not authenticated for private repository Beykus-Y/Jarvis-Core. "
                        "Authenticate with 'gh auth login' (repo scope) and re-run bootstrap-install.sh."
                    )
                raise AutoUpdateError(f"gh release download failed for {asset_name} (exit {proc.returncode})")
            downloaded = Path(tmp_dl) / asset_name
            if not downloaded.is_file() or downloaded.is_symlink():
                raise AutoUpdateError(f"gh release download did not produce expected asset {asset_name}")
            if downloaded.stat().st_size > max_bytes:
                raise AutoUpdateError(f"Downloaded asset {asset_name} exceeded max size")
            os.replace(downloaded, dest_path)
            return dest_path

    current = f"https://github.com/{REPOSITORY}/releases/download/{tag}/{asset_name}"
    for _ in range(5):
        parsed = urlsplit(current)
        if parsed.scheme != "https" or parsed.hostname not in ALLOWED_DOWNLOAD_HOSTS:
            raise AutoUpdateError(f"Disallowed download host: {parsed.hostname}")
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        conn = http.client.HTTPSConnection(parsed.hostname, parsed.port or 443, timeout=timeout)
        try:
            conn.request(
                "GET",
                path,
                headers={
                    "Accept": "application/octet-stream",
                    "User-Agent": "jarvis-core-auto-updater/1.0",
                },
            )
            resp = conn.getresponse()
            if resp.status in {301, 302, 303, 307, 308}:
                location = resp.getheader("Location")
                resp.read()
                if not location:
                    raise AutoUpdateError("Redirect missing Location header")
                current = location
                continue
            if resp.status != 200:
                resp.read()
                raise AutoUpdateError(f"Download failed for {asset_name}: HTTP {resp.status}")
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            total = 0
            with dest_path.open("wb") as out:
                while True:
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        raise AutoUpdateError(f"Downloaded asset {asset_name} exceeded max size")
                    out.write(chunk)
            return dest_path
        except (OSError, http.client.HTTPException) as exc:
            raise AutoUpdateError(f"Network error downloading {asset_name}: {exc}") from exc
        finally:
            conn.close()
    raise AutoUpdateError(f"Too many redirects downloading {asset_name}")


def parse_sha256sums(text: str) -> dict[str, str]:
    sums: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        digest = parts[0].lower()
        filename = parts[-1].lstrip("*")
        if SHA256_RE.fullmatch(digest):
            sums[Path(filename).name] = digest
    return sums


def validate_request_record(data: Any) -> dict[str, Any]:
    if not isinstance(data, Mapping):
        raise AutoUpdateError("Update request must be a JSON object")
    schema_version = data.get("schema_version")
    if type(schema_version) is not int or schema_version not in {1, 2}:
        raise AutoUpdateError("Unsupported update request schema_version")
    if data.get("repository") != REPOSITORY:
        raise AutoUpdateError("Update request repository mismatch")
    update_id = str(data.get("update_id") or "")
    tag = str(data.get("release_tag") or "")
    commit = str(data.get("commit") or "")
    asset_name = str(data.get("asset_name") or "")
    asset_sha256 = str(data.get("asset_sha256") or "")
    expires_at = str(data.get("expires_at") or "")
    if not UPDATE_ID_RE.fullmatch(update_id):
        raise AutoUpdateError("Invalid update_id")
    if not TAG_RE.fullmatch(tag):
        raise AutoUpdateError("Invalid release_tag")
    if not COMMIT_RE.fullmatch(commit):
        raise AutoUpdateError("Invalid commit SHA")
    expected_asset = f"jarvis-core-offline-{commit}.tar.zst"
    if asset_name != expected_asset:
        raise AutoUpdateError(f"Unexpected asset_name: {asset_name}")
    if not SHA256_RE.fullmatch(asset_sha256):
        raise AutoUpdateError("Invalid asset_sha256")
    worker_slots = data.get("worker_slots")
    if (schema_version == 1 and "worker_slots" in data) or (schema_version == 2 and "worker_slots" not in data):
        raise AutoUpdateError("Update request schema_version does not match worker_slots")
    if schema_version == 2 and (type(worker_slots) is not int or worker_slots not in {1, 2, 3}):
        raise AutoUpdateError("worker_slots must be an integer from 1 through 3")
    if _parse_iso(expires_at) <= datetime.now(timezone.utc):
        raise AutoUpdateError("Update request has expired")
    updater_name = data.get("updater_asset_name")
    updater_sha = data.get("updater_asset_sha256")
    if updater_name is not None and (
        updater_name != f"jarvis-core-updater-runtime-{commit}.tar.zst"
        or not (isinstance(updater_sha, str) and SHA256_RE.fullmatch(updater_sha))
    ):
        updater_name = None
        updater_sha = None
    validated = {
        "schema_version": schema_version,
        "repository": REPOSITORY,
        "update_id": update_id,
        "release_tag": tag,
        "commit": commit,
        "asset_name": asset_name,
        "asset_sha256": asset_sha256,
        "updater_asset_name": updater_name,
        "updater_asset_sha256": updater_sha,
        "expires_at": expires_at,
    }
    if worker_slots is not None:
        validated["worker_slots"] = worker_slots
    return validated


def _replace_env_file(path: Path, content: bytes) -> None:
    """Atomically replace a trusted system EnvironmentFile without following symlinks."""
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise AutoUpdateError("Worker-slot EnvironmentFile must be a regular file")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
            os.fchmod(handle.fileno(), stat.S_IMODE(info.st_mode))
            if os.geteuid() == 0:
                os.fchown(handle.fileno(), info.st_uid, info.st_gid)
        os.replace(tmp_path, path)
        dir_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        tmp_path.unlink(missing_ok=True)


def effective_worker_slots(path: Path) -> int:
    """Read one systemd EnvironmentFile setting; an omitted setting means code default 1."""
    if path.is_symlink() or not path.is_file():
        raise AutoUpdateError("Worker-slot EnvironmentFile is missing or not a regular file")
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except UnicodeDecodeError as exc:
        raise AutoUpdateError("Worker-slot EnvironmentFile is not UTF-8") from exc
    declarations = [
        line
        for line in lines
        if "=" in line and line.strip().split("=", 1)[0].strip() == "JARVIS_AGENT_MAX_CONCURRENCY"
    ]
    if len(declarations) > 1:
        raise AutoUpdateError("Worker-slot EnvironmentFile contains duplicate concurrency settings")
    if not declarations:
        return 1
    value = parse_env_file(path).get("JARVIS_AGENT_MAX_CONCURRENCY")
    if value not in {"1", "2", "3"}:
        raise AutoUpdateError("Worker-slot EnvironmentFile has an invalid concurrency setting")
    return int(value)


def validate_worker_slot_pair(core_env: Path, worker_env: Path) -> int:
    """Fail before drain if the running control and worker files disagree."""
    core_slots = effective_worker_slots(core_env)
    worker_slots = effective_worker_slots(worker_env)
    if core_slots != worker_slots:
        raise AutoUpdateError("Control and worker slot settings disagree; refusing slot update")
    return core_slots


def _durable_copy(source: Path, destination: Path) -> None:
    shutil.copy2(source, destination)
    os.chmod(destination, 0o600)
    with destination.open("rb") as handle:
        os.fsync(handle.fileno())
    dir_fd = os.open(destination.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _durable_write_new(path: Path, data: bytes) -> None:
    with path.open("xb") as handle:
        handle.write(data)
        handle.flush()
        os.fchmod(handle.fileno(), 0o600)
        os.fsync(handle.fileno())
    dir_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def set_worker_slots_in_env_file(path: Path, slots: int) -> bytes:
    """Set only the typed worker limit; return original bytes for exact rollback."""
    if type(slots) is not int or slots not in {1, 2, 3}:
        raise AutoUpdateError("worker_slots must be an integer from 1 through 3")
    if path.is_symlink() or not path.is_file():
        raise AutoUpdateError("Worker-slot EnvironmentFile is missing or not a regular file")
    original = path.read_bytes()
    try:
        text = original.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise AutoUpdateError("Worker-slot EnvironmentFile is not UTF-8") from exc
    lines = text.splitlines(keepends=True)
    matches = [
        i
        for i, line in enumerate(lines)
        if "=" in line and line.strip().split("=", 1)[0].strip() == "JARVIS_AGENT_MAX_CONCURRENCY"
    ]
    if len(matches) > 1:
        raise AutoUpdateError("Worker-slot EnvironmentFile contains duplicate concurrency settings")
    replacement = f"JARVIS_AGENT_MAX_CONCURRENCY={slots}"
    if matches:
        i = matches[0]
        ending = "\n" if lines[i].endswith("\n") else ""
        lines[i] = replacement + ending
    else:
        if lines and not lines[-1].endswith(("\n", "\r")):
            lines[-1] += "\n"
        lines.append(replacement + "\n")
    _replace_env_file(path, "".join(lines).encode("utf-8"))
    return original


def restore_env_file(path: Path, original: bytes) -> None:
    """Restore an exact EnvironmentFile snapshot atomically."""
    if path.is_symlink() or not path.is_file():
        raise AutoUpdateError("Cannot safely restore missing or non-regular EnvironmentFile")
    _replace_env_file(path, original)


def verify_worker_slots_report(report: Mapping[str, Any], slots: int) -> None:
    """Require live, explicit control and worker evidence before maintenance resumes."""
    limits = report.get("resource_limits")
    worker = report.get("worker_runtime")
    if (
        not isinstance(limits, Mapping)
        or type(limits.get("max_concurrency")) is not int
        or limits.get("max_concurrency") != slots
    ):
        raise AutoUpdateError("Running control runtime did not verify the requested worker slots")
    if (
        not isinstance(worker, Mapping)
        or worker.get("status") != "ready"
        or type(worker.get("max_concurrency")) is not int
        or worker.get("max_concurrency") != slots
    ):
        reason_code = worker.get("reason_code") if isinstance(worker, Mapping) else None
        allowed_reasons = {
            "worker_not_isolated",
            "worker_spool_not_traversable",
            "worker_identity_unavailable_or_invalid",
            "worker_identity_pid_invalid",
            "worker_process_not_running",
            "worker_identity_heartbeat_invalid",
            "worker_identity_heartbeat_stale",
            "worker_identity_limits_invalid",
            "worker_concurrency_mismatch",
            "worker_identity_verified",
        }
        if reason_code not in allowed_reasons:
            reason_code = "worker_report_unavailable_or_invalid"
        raise AutoUpdateError(f"Running isolated worker verification failed: {reason_code}")


class ReplayLedger:
    """Persistent one-time consumption ledger so no update_id can ever replay."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def _load(self) -> set[str]:
        if not self.path.is_file():
            return set()
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return {str(item) for item in data}
        except Exception:  # noqa: BLE001
            pass
        return set()

    def consume(self, update_id: str) -> bool:
        """Return True if update_id is new and now recorded; False if already consumed."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        seen = self._load()
        if update_id in seen:
            return False
        seen.add(update_id)
        fd, tmp_name = tempfile.mkstemp(prefix=".ledger-", dir=self.path.parent)
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(sorted(seen), handle)
                handle.flush()
                os.fchmod(handle.fileno(), 0o600)
                os.fsync(handle.fileno())
            os.replace(tmp_path, self.path)
        finally:
            tmp_path.unlink(missing_ok=True)
        return True


@dataclass
class AutoUpdaterHooks:
    download_asset: Callable[[str, str, Path], Path] | None = None
    begin_maintenance: Callable[[str | None], dict[str, Any]] | None = None
    health_check: Callable[[str | None, int], dict[str, Any]] | None = None
    agent_limits_check: Callable[[str | None], dict[str, Any]] | None = None
    resume_maintenance: Callable[[str | None, int], dict[str, Any]] | None = None


def _read_maintenance_token(path: Path) -> str | None:
    if not path.is_file() or path.is_symlink():
        return None
    token = path.read_text(encoding="utf-8").strip()
    return token or None


def _record_outcome(
    *,
    outbox_dir: Path,
    update_id: str,
    commit: str,
    status: str,
    started_at: str,
    health: dict[str, bool],
    rollback: str,
    owner_uid: int | None = None,
    reader_gid: int | None = None,
) -> Path:
    uid = os.geteuid() if owner_uid is None else owner_uid
    gid = reader_gid
    if gid is None and uid == 0:
        try:
            gid = grp.getgrnam(UPDATER_CONTROL_GROUP).gr_gid
        except KeyError:
            gid = None
    outbox = DurableOutcomeOutbox(outbox_dir, owner_uid=uid, reader_gid=gid)
    outcome = TerminalOutcome(
        update_id=update_id,
        commit=commit,
        status=status,
        timestamps={"started_at": started_at, "completed_at": _utc_now_canonical()},
        health=health,
        rollback=rollback,
    )
    return outbox.record(outcome)


def apply_confirmed_request(
    request: Mapping[str, Any],
    *,
    paths: BootstrapPaths | None = None,
    system_python: Path = Path("/usr/bin/python3.10"),
    host: str = "127.0.0.1",
    port: int = 8765,
    manage_systemd: bool = True,
    core_user: str | None = CORE_USER,
    hooks: AutoUpdaterHooks | None = None,
    outbox_reader_gid: int | None = None,
) -> dict[str, Any]:
    """Download, verify, and apply one owner-confirmed update request with rollback + outbox outcome."""
    paths = paths or BootstrapPaths()
    hooks = hooks or AutoUpdaterHooks()
    started_at = _utc_now_canonical()
    req = validate_request_record(request)
    update_id = req["update_id"]
    tag = req["release_tag"]
    commit = req["commit"]
    asset_name = req["asset_name"]
    expected_sha = req["asset_sha256"]
    requested_worker_slots = req.get("worker_slots")

    if requested_worker_slots is not None:
        validate_worker_slot_pair(paths.env_file, paths.worker_env_file)
    env_values = parse_env_file(paths.env_file)
    oauth_enabled = env_values.get("JARVIS_AUTH_MODE", "oauth").lower() == "oauth"
    maint_token = _read_maintenance_token(paths.maintenance_token_file) if oauth_enabled else None

    core_uid: int | None = None
    core_gid: int | None = None
    if os.geteuid() == 0 and core_user:
        pw = pwd.getpwnam(core_user)
        core_uid, core_gid = pw.pw_uid, pw.pw_gid

    downloader = hooks.download_asset or (
        lambda t, name, dst: download_release_asset(
            tag=t,
            asset_name=name,
            dest_path=dst,
            token_file=paths.github_token_file,
        )
    )

    health_flags = {
        "database": False,
        "api": False,
        "mcp": False,
        "supervisor": False,
        "worker": False,
    }

    with tempfile.TemporaryDirectory(prefix=f"jarvis-upd-{update_id}-") as tmp:
        work = Path(tmp)
        # 1. Download SHA256SUMS and bundle from fixed GitHub Release.
        sums_path = downloader(tag, "SHA256SUMS", work / "SHA256SUMS")
        sums = parse_sha256sums(sums_path.read_text(encoding="utf-8"))
        if sums.get(asset_name) != expected_sha:
            raise AutoUpdateError(f"Release SHA256SUMS mismatch for {asset_name}")

        bundle_path = downloader(tag, asset_name, work / asset_name)
        actual_sha = sha256_file(bundle_path)
        if actual_sha != expected_sha:
            raise AutoUpdateError(f"Downloaded bundle SHA-256 mismatch: expected {expected_sha}, got {actual_sha}")

        # Optional updater runtime bundle from the same release.
        updater_bundle_path: Path | None = None
        if (
            req["updater_asset_name"]
            and req["updater_asset_sha256"]
            and sums.get(req["updater_asset_name"]) == req["updater_asset_sha256"]
        ):
            candidate_upd = downloader(tag, req["updater_asset_name"], work / req["updater_asset_name"])
            if sha256_file(candidate_upd) == req["updater_asset_sha256"]:
                updater_bundle_path = candidate_upd

        # 2. Extract immutable release BEFORE draining live services.
        new_app_dir = paths.release_root / commit
        if new_app_dir.exists():
            shutil.rmtree(new_app_dir)
        safe_extract_tar_zst(bundle_path, new_app_dir, expected_prefix="release")
        app_cli = new_app_dir / ".venv/bin/jarvis-core"
        if not app_cli.is_file():
            raise AutoUpdateError(f"Extracted bundle missing CLI: {app_cli}")

        # 3. Drain live Core into health_only via maintenance gate.
        if hooks.begin_maintenance is not None:
            drain_state = hooks.begin_maintenance(maint_token)
        else:
            drain_state = _mcp_call(
                host=host,
                port=port,
                token=maint_token,
                tool_name="begin_maintenance",
                arguments={"timeout_seconds": 300.0},
                timeout=310.0,
            )
        if drain_state.get("mode") != "health_only" or drain_state.get("active") != 0:
            raise AutoUpdateError(f"Maintenance drain did not reach idle health_only: {drain_state}")
        generation = int(drain_state["generation"])

        # 4. Stop services, create verified backup, migrate DB, atomic symlink switch, restart.
        previous_release = os.readlink(paths.current_link) if paths.current_link.is_symlink() else None
        backup_dir = paths.backup_root / update_id
        backup_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(backup_dir, 0o700)
        backup_db = backup_dir / "jarvis.db"
        backup_key = backup_dir / "secrets.key"
        env_snapshots: dict[Path, bytes] = {}

        switched = False
        try:
            if manage_systemd:
                for unit in STOP_ORDER:
                    _systemctl(["stop", unit], check=False)
                _wait_units_inactive(STOP_ORDER)

            backup_sqlite(paths.database, backup_db)
            shutil.copy2(paths.secrets_key, backup_key)
            os.chmod(backup_key, 0o600)
            if paths.env_file.is_file():
                shutil.copy2(paths.env_file, backup_dir / "jarvis.env")
                os.chmod(backup_dir / "jarvis.env", 0o600)
            if requested_worker_slots is not None:
                for path, backup_name in (
                    (paths.env_file, "jarvis.env"),
                    (paths.worker_env_file, "worker.env"),
                ):
                    original = path.read_bytes()
                    _durable_copy(path, backup_dir / backup_name)
                    env_snapshots[path] = original
            if previous_release:
                _durable_write_new(backup_dir / "previous-release.txt", (previous_release + "\n").encode("utf-8"))
            if requested_worker_slots is not None:
                for env_path in (paths.env_file, paths.worker_env_file):
                    set_worker_slots_in_env_file(env_path, requested_worker_slots)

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
                integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
            finally:
                conn.close()
            if integrity != "ok":
                raise AutoUpdateError(f"Post-migration integrity_check failed: {integrity}")
            health_flags["database"] = True

            atomic_symlink(new_app_dir, paths.current_link)
            switched = True

            if manage_systemd:
                _systemctl(["daemon-reload"])
                for unit in START_ORDER:
                    _systemctl(["start", unit])
                health_flags["worker"] = (
                    _systemctl(["is-active", "jarvis-core-worker.service"], check=False).stdout.strip() == "active"
                )
                health_flags["supervisor"] = (
                    _systemctl(["is-active", "jarvis-core-supervisor.service"], check=False).stdout.strip() == "active"
                )
            else:
                health_flags["worker"] = True
                health_flags["supervisor"] = True

            if hooks.health_check is not None:
                hooks.health_check(maint_token, generation)
            else:
                wait_for_health_fenced(
                    host=host,
                    port=port,
                    token=maint_token,
                    expected_generation=generation,
                    oauth_enabled=oauth_enabled,
                )
            health_flags["api"] = True
            health_flags["mcp"] = True

            if requested_worker_slots is not None:
                if hooks.agent_limits_check is not None:
                    limits_report = hooks.agent_limits_check(maint_token)
                else:
                    limits_report = _mcp_call(
                        host=host,
                        port=port,
                        token=maint_token,
                        tool_name="get_agent_limits",
                        arguments={},
                    )
                verify_worker_slots_report(limits_report, requested_worker_slots)

            if hooks.resume_maintenance is not None:
                hooks.resume_maintenance(maint_token, generation)
            else:
                _mcp_call(
                    host=host,
                    port=port,
                    token=maint_token,
                    tool_name="resume_maintenance",
                    arguments={"generation": generation},
                )

            # Update independent updater runtime atomically for future updates (best effort after core is healthy).
            if updater_bundle_path is not None:
                try:
                    new_updater_dir = paths.updater_release_root / commit
                    install_updater_runtime_bundle(
                        updater_bundle_path,
                        new_updater_dir,
                        system_python=system_python,
                    )
                    atomic_symlink(new_updater_dir, paths.updater_current_link)
                except Exception:  # noqa: BLE001
                    logger.warning("Failed to self-update updater runtime; core update succeeded", exc_info=True)

            outbox_file = _record_outcome(
                outbox_dir=paths.update_outbox_dir,
                update_id=update_id,
                commit=commit,
                status="succeeded",
                started_at=started_at,
                health=health_flags,
                rollback="not_needed",
                reader_gid=outbox_reader_gid,
            )
            return {
                "update_id": update_id,
                "commit": commit,
                "status": "succeeded",
                "rollback": "not_needed",
                "outbox_file": str(outbox_file),
            }
        except Exception as exc:  # noqa: BLE001
            logger.error("Update %s failed (%s); attempting rollback", update_id, exc)
            rollback_ok = False
            try:
                if manage_systemd:
                    for unit in STOP_ORDER:
                        _systemctl(["stop", unit], check=False)
                    _wait_units_inactive(STOP_ORDER, timeout_seconds=20.0)
                if switched and previous_release:
                    atomic_symlink(Path(previous_release), paths.current_link)
                if backup_db.is_file():
                    restore_sqlite(backup_db, paths.database, uid=core_uid, gid=core_gid)
                if backup_key.is_file():
                    shutil.copy2(backup_key, paths.secrets_key)
                    os.chmod(paths.secrets_key, 0o600)
                    if core_uid is not None and core_gid is not None and os.geteuid() == 0:
                        os.chown(paths.secrets_key, core_uid, core_gid)
                for env_path, original in env_snapshots.items():
                    restore_env_file(env_path, original)
                if manage_systemd:
                    _systemctl(["daemon-reload"], check=False)
                    for unit in START_ORDER:
                        _systemctl(["start", unit], check=False)
                if hooks.resume_maintenance is not None:
                    hooks.resume_maintenance(maint_token, generation)
                else:
                    wait_for_health_fenced(
                        host=host,
                        port=port,
                        token=maint_token,
                        expected_generation=generation,
                        oauth_enabled=oauth_enabled,
                    )
                    _mcp_call(
                        host=host,
                        port=port,
                        token=maint_token,
                        tool_name="resume_maintenance",
                        arguments={"generation": generation},
                    )
                rollback_ok = True
            except Exception:  # noqa: BLE001
                logger.exception("Rollback for %s failed; manual recovery required", update_id)

            final_status = "rolled_back" if rollback_ok else "manual_recovery"
            rollback_status = "completed" if rollback_ok else "failed"
            outbox_file = _record_outcome(
                outbox_dir=paths.update_outbox_dir,
                update_id=update_id,
                commit=commit,
                status=final_status,
                started_at=started_at,
                health=health_flags,
                rollback=rollback_status,
                reader_gid=outbox_reader_gid,
            )
            return {
                "update_id": update_id,
                "commit": commit,
                "status": final_status,
                "rollback": rollback_status,
                "error": str(exc),
                "outbox_file": str(outbox_file),
            }


def process_pending_requests(
    *,
    paths: BootstrapPaths | None = None,
    system_python: Path = Path("/usr/bin/python3.10"),
    host: str = "127.0.0.1",
    port: int = 8765,
    manage_systemd: bool = True,
    core_user: str | None = CORE_USER,
    hooks: AutoUpdaterHooks | None = None,
    outbox_reader_gid: int | None = None,
) -> list[dict[str, Any]]:
    """Process all owner-confirmed requests in update-requests/ under an exclusive lock."""
    paths = paths or BootstrapPaths()
    state_dir = paths.updater_state_root / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / "auto-updater.lock"
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    results: list[dict[str, Any]] = []
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        if not paths.update_requests_dir.is_dir():
            return results
        ledger = ReplayLedger(state_dir / "consumed-updates.json")
        expected_uid = pwd.getpwnam(core_user).pw_uid if (os.geteuid() == 0 and core_user) else None

        for req_path in sorted(paths.update_requests_dir.glob("*.json")):
            try:
                info = req_path.lstat()
                if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_size > MAX_REQUEST_BYTES:
                    logger.warning("Ignoring unsafe update request file: %s", req_path.name)
                    req_path.unlink(missing_ok=True)
                    continue
                if expected_uid is not None and info.st_uid != expected_uid:
                    logger.warning("Ignoring update request not owned by %s: %s", core_user, req_path.name)
                    req_path.unlink(missing_ok=True)
                    continue
                raw = json.loads(req_path.read_text(encoding="utf-8"))
                validated = validate_request_record(raw)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Discarding invalid update request %s: %s", req_path.name, exc)
                req_path.unlink(missing_ok=True)
                continue

            # Consume request file & replay ledger BEFORE any mutation.
            req_path.unlink(missing_ok=True)
            if not ledger.consume(validated["update_id"]):
                logger.warning("Skipping replayed update_id %s", validated["update_id"])
                continue

            try:
                outcome = apply_confirmed_request(
                    validated,
                    paths=paths,
                    system_python=system_python,
                    host=host,
                    port=port,
                    manage_systemd=manage_systemd,
                    core_user=core_user,
                    hooks=hooks,
                    outbox_reader_gid=outbox_reader_gid,
                )
                results.append(outcome)
            except Exception as exc:  # noqa: BLE001
                logger.exception("Auto-update %s failed before apply", validated["update_id"])
                outbox_file = _record_outcome(
                    outbox_dir=paths.update_outbox_dir,
                    update_id=validated["update_id"],
                    commit=validated["commit"],
                    status="manual_recovery",
                    started_at=_utc_now_canonical(),
                    health={
                        "database": False,
                        "api": False,
                        "mcp": False,
                        "supervisor": False,
                        "worker": False,
                    },
                    rollback="not_attempted",
                    reader_gid=outbox_reader_gid,
                )
                results.append(
                    {
                        "update_id": validated["update_id"],
                        "commit": validated["commit"],
                        "status": "manual_recovery",
                        "error": str(exc),
                        "outbox_file": str(outbox_file),
                    }
                )
        return results
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="jarvis-core-auto-updater")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    if os.geteuid() != 0:
        print("ERROR: auto_updater must run as root.", file=sys.stderr)
        return 1
    results = process_pending_requests(host=args.host, port=args.port)
    if results:
        print(json.dumps(results, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
