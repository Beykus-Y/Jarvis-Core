"""Fixed-target local operator apply adapter.

The adapter accepts only a staged release id. The shipped MCP server does not
expose it. The independent root-only CLI requires the owner-managed fixed
configuration, a one-time signed ticket, live Actions verification, and a
trusted local ``jarvis.maintenance`` token source. Tests inject disposable
paths and service-control doubles.
"""

from __future__ import annotations

import fcntl
import grp
import hashlib
import http.client
import json
import os
import pwd
import shutil
import sqlite3
import stat
import subprocess
import tarfile
import tempfile
import time
from collections.abc import Callable, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Protocol

from .operator_config import OPERATOR_CONFIG, OwnerApplyConfig, verify_current_owner_config
from .update_event_bridge import DurableOutcomeOutbox, TerminalOutcome
from .update_runner import (
    APPROVAL_ID_RE,
    MAX_ARTIFACT_BYTES,
    UpdateApplyDisabled,
    UpdateVerificationError,
    VerifiedRelease,
    _decode_object,
    _exact_fields,
)

SYSTEMCTL = Path("/usr/bin/systemctl")
ZSTD = Path("/usr/bin/zstd")
SYSTEM_UNITS = (
    "jarvis-core.service",
    "jarvis-core-supervisor.service",
    "jarvis-core-worker.service",
)
STOP_ORDER = (SYSTEM_UNITS[2], SYSTEM_UNITS[1], SYSTEM_UNITS[0])
START_ORDER = (SYSTEM_UNITS[2], SYSTEM_UNITS[1], SYSTEM_UNITS[0])
UNIT_DIRECTORY = Path("/etc/systemd/system")
MCP_HOST = "127.0.0.1"
MCP_PORT = 8765
MCP_PATH = "/mcp"
MAX_BUNDLE_FILES = 100_000
MAX_BUNDLE_UNPACKED = 4 * 1024**3
MAX_CONFIG_BYTES = 16 * 1024**2
MAX_KEY_BYTES = 1024 * 1024
MAX_DB_BYTES = 8 * 1024**3
DEFAULT_DRAIN_SECONDS = 300
STOP_WAIT_SECONDS = 20
STOP_POLL_SECONDS = 0.05
APPROVED_OUTBOX_GROUP = "jarvis-control"
EXPECTED_UNIT_COMMANDS = {
    "jarvis-core.service": (
        "/opt/jarvis-core-current/.venv/bin/jarvis-core serve --host 127.0.0.1 --port 8765",
        "/opt/jarvis-core-current",
        "jarvis-core",
        "/etc/jarvis-core/jarvis.env",
    ),
    "jarvis-core-supervisor.service": (
        "/opt/jarvis-core-current/.venv/bin/jarvis-core supervisor --data-dir /var/lib/jarvis-core",
        "/opt/jarvis-core-current",
        "jarvis-core",
        "/etc/jarvis-core/jarvis.env",
    ),
    "jarvis-core-worker.service": (
        "/opt/jarvis-core-current/.venv/bin/jarvis-core agent-worker --worker-root /var/lib/jarvis-worker",
        "/opt/jarvis-core-current",
        "jarvis-exec",
        "/etc/jarvis-worker/worker.env",
    ),
}
UNIT_COMMAND_HOOKS = {"ExecCondition", "ExecStartPre", "ExecStartPost", "ExecReload", "ExecStop", "ExecStopPost"}


def validate_fixed_unit_text(unit: str, text: str) -> bool:
    """Accept only the reviewed installed-release command for a fixed service."""
    expected = EXPECTED_UNIT_COMMANDS.get(unit)
    if expected is None or len(text) > 64 * 1024:
        return False
    directives: dict[str, list[str]] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", ";")) or "=" not in line:
            continue
        key, value = line.split("=", 1)
        directives.setdefault(key, []).append(value.strip())
    exec_start, working_directory, service_user, environment_file = expected
    return (
        all(key not in directives for key in UNIT_COMMAND_HOOKS)
        and directives.get("ExecStart") == [exec_start]
        and directives.get("WorkingDirectory") == [working_directory]
        and directives.get("User") == [service_user]
        and directives.get("EnvironmentFile") == [environment_file]
    )


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("short write to fixed updater file")
        view = view[written:]


def approved_outbox_reader_gid() -> int:
    """Resolve the dedicated control reader group from the local system database."""
    try:
        group = grp.getgrnam(APPROVED_OUTBOX_GROUP)
        worker = pwd.getpwnam("jarvis-exec")
    except KeyError as exc:
        raise UpdateApplyDisabled("approved outbox reader group or worker account is not installed") from exc
    try:
        worker_groups = os.getgrouplist(worker.pw_name, worker.pw_gid)
    except OSError as exc:
        raise UpdateApplyDisabled("isolated worker group membership could not be verified") from exc
    if group.gr_gid <= 0 or group.gr_gid in worker_groups or worker.pw_name in group.gr_mem:
        raise UpdateApplyDisabled("approved outbox reader group overlaps the isolated worker account")
    readers = set(group.gr_mem)
    try:
        readers.update(account.pw_name for account in pwd.getpwall() if account.pw_gid == group.gr_gid)
        for name in readers:
            pwd.getpwnam(name)
    except KeyError as exc:
        raise UpdateApplyDisabled("approved outbox group contains an unresolved local account") from exc
    readers.discard("root")
    if not readers:
        raise UpdateApplyDisabled("approved outbox group has no installed control reader")
    return group.gr_gid


@dataclass(frozen=True)
class TargetPaths:
    release_root: Path
    current_link: Path
    database: Path
    encryption_key: Path
    service_config: Path
    backup_root: Path
    journal_root: Path
    terminal_outbox: Path
    disposable_root: Path

    @classmethod
    def system(cls) -> TargetPaths:
        return cls(
            release_root=Path("/opt/jarvis-core-releases"),
            current_link=Path("/opt/jarvis-core-current"),
            database=Path("/var/lib/jarvis-core/jarvis.db"),
            encryption_key=Path("/var/lib/jarvis-core/secrets.key"),
            service_config=Path("/etc/jarvis-core/jarvis.env"),
            backup_root=Path("/var/backups/jarvis-core-updater"),
            journal_root=Path("/var/lib/jarvis-core-updater/apply-journal"),
            terminal_outbox=Path("/var/lib/jarvis-core-updater/update-outbox"),
            disposable_root=Path("/etc/jarvis-core-updater/disposable-target"),
        )


@dataclass(frozen=True)
class MaintenanceState:
    mode: str
    generation: int
    active: int
    active_tasks_known: bool
    accepting_work: bool
    state: str


@dataclass(frozen=True)
class ApplyHealth:
    database: bool
    api: bool
    mcp: bool
    supervisor: bool
    worker: bool
    fence_held: bool
    known: bool = True
    degraded: bool = False

    @property
    def healthy(self) -> bool:
        return (
            self.known
            and not self.degraded
            and all((self.database, self.api, self.mcp, self.supervisor, self.worker, self.fence_held))
        )

    def outcome_fields(self) -> dict[str, bool]:
        return {
            "database": self.database,
            "api": self.api,
            "mcp": self.mcp,
            "supervisor": self.supervisor,
            "worker": self.worker,
        }


class MaintenanceTokenSource(Protocol):
    def get_access_token(self, *, scopes: tuple[str, ...]) -> str: ...


class FileMaintenanceTokenSource:
    """Read an owner-provisioned loopback maintenance token without logging it."""

    TOKEN_PATH = Path("/etc/jarvis-core-updater/maintenance-token")
    REQUIRED_SCOPES = ("jarvis.read", "jarvis.maintenance")

    def __init__(self, path: Path = TOKEN_PATH, *, owner_uid: int = 0) -> None:
        self.path = path
        self.owner_uid = owner_uid

    def get_access_token(self, *, scopes: tuple[str, ...]) -> str:
        from .update_runner import _check_directory_chain, _read_regular

        if scopes != self.REQUIRED_SCOPES:
            raise UpdateVerificationError("maintenance token requested with an unapproved scope set")
        _check_directory_chain(self.path.parent, owner_uid=self.owner_uid)
        raw = _read_regular(
            self.path,
            owner_uid=self.owner_uid,
            max_bytes=8192,
            required_mode=0o400,
        )
        try:
            token = raw.decode("ascii")
        except UnicodeDecodeError as exc:
            raise UpdateVerificationError("maintenance token file is not valid ASCII") from exc
        if token.endswith("\n"):
            token = token[:-1]
        if not token or "\n" in token or "\r" in token:
            raise UpdateVerificationError("maintenance token file must contain one token")
        return token


class MaintenanceControl(Protocol):
    def status(self) -> MaintenanceState: ...

    def begin(self, *, timeout_seconds: int) -> MaintenanceState: ...

    def resume(self, *, generation: int) -> MaintenanceState: ...

    def authenticated_health(self) -> tuple[bool, bool]: ...


class ApplyServiceControl(Protocol):
    def preflight(self) -> None: ...

    def stop_all(self) -> None: ...

    def start_all(self) -> None: ...

    def active(self, unit: str) -> bool: ...


class ReleaseInstaller(Protocol):
    def install(self, release: VerifiedRelease, release_root: Path) -> Path: ...


def _decode_mcp_response(raw: bytes, content_type: str) -> dict[str, Any]:
    if content_type.startswith("text/event-stream"):
        for line in raw.decode("utf-8", errors="strict").splitlines():
            if line.startswith("data:"):
                return _decode_object(line[5:].strip().encode(), label="MCP response")
        raise UpdateVerificationError("MCP response contained no data frame")
    return _decode_object(raw, label="MCP response")


class FixedLocalMaintenanceControl:
    """MCP maintenance client pinned to loopback, MCP path, and three tools."""

    def __init__(self, token_source: MaintenanceTokenSource, *, timeout_seconds: float = 10):
        self.token_source = token_source
        self.timeout_seconds = timeout_seconds

    def _call(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        if name not in {"get_maintenance_status", "begin_maintenance", "resume_maintenance", "ping", "get_server_info"}:
            raise UpdateVerificationError("maintenance adapter refused an unapproved MCP tool")
        token = self.token_source.get_access_token(scopes=("jarvis.read", "jarvis.maintenance"))
        if not isinstance(token, str) or not token or "\n" in token or "\r" in token:
            raise UpdateVerificationError("trusted maintenance token source returned an invalid token")
        body = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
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
            separators=(",", ":"),
        )
        connection = http.client.HTTPConnection(MCP_HOST, MCP_PORT, timeout=self.timeout_seconds)
        try:
            connection.request(
                "POST",
                MCP_PATH,
                body=body,
                headers={
                    "Accept": "application/json, text/event-stream",
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {token}",
                    "Mcp-Protocol-Version": "2026-07-28",
                    "Mcp-Method": "tools/call",
                    "Mcp-Name": name,
                },
            )
            response = connection.getresponse()
            raw = response.read(1024 * 1024 + 1)
            if response.status != 200 or len(raw) > 1024 * 1024:
                raise UpdateVerificationError(f"authenticated MCP {name} call failed closed")
            payload = _decode_mcp_response(raw, response.getheader("Content-Type", ""))
            if "error" in payload:
                raise UpdateVerificationError(f"authenticated MCP {name} call was rejected")
            result = payload.get("result", {}).get("structuredContent")
            if not isinstance(result, dict):
                raise UpdateVerificationError(f"authenticated MCP {name} response was incomplete")
            return result
        except (OSError, http.client.HTTPException) as exc:
            raise UpdateVerificationError(f"authenticated MCP {name} response is unknown") from exc
        finally:
            connection.close()

    @staticmethod
    def _state(value: Mapping[str, Any]) -> MaintenanceState:
        required = {
            "mode",
            "generation",
            "active",
            "active_tasks_known",
            "accepting_work",
            "state",
        }
        if not required.issubset(value):
            raise UpdateVerificationError("maintenance status is missing safety evidence")
        mode = value["mode"]
        generation = value["generation"]
        active = value["active"]
        active_known = value["active_tasks_known"]
        accepting = value["accepting_work"]
        status = value["state"]
        if (
            not isinstance(mode, str)
            or mode not in {"normal", "draining", "health_only", "error", "unknown"}
            or type(generation) is not int
            or generation < 0
            or type(active) is not int
            or active < 0
            or type(active_known) is not bool
            or type(accepting) is not bool
            or not isinstance(status, str)
            or status not in {"observed", "unknown", "error"}
        ):
            raise UpdateVerificationError("maintenance status is malformed")
        return MaintenanceState(mode, generation, active, active_known, accepting, status)

    @classmethod
    def _transition_state(
        cls,
        value: Mapping[str, Any],
        *,
        mode: str,
        state: str,
        generation_after: int | None = None,
    ) -> MaintenanceState:
        """Validate one exact runtime transition response, then normalize its state label.

        Runtime uses ``state=health_only`` for a completed drain and
        ``state=normal`` for a committed resume. Ordinary status reads use
        ``state=observed``. Only these operation-specific pairs are accepted;
        the transition checks make them safe to represent internally as
        ``observed`` for the adapter's shared fence matcher.
        """
        if not isinstance(value, Mapping) or value.get("mode") != mode or value.get("state") != state:
            raise UpdateVerificationError("maintenance transition response did not match the requested operation")
        normalized = dict(value)
        normalized["state"] = "observed"
        result = cls._state(normalized)
        if mode == "health_only":
            if (
                state != "health_only"
                or result.generation < 1
                or result.active_tasks_known is not True
                or result.active != 0
                or result.accepting_work is not False
            ):
                raise UpdateVerificationError("maintenance drain response did not prove a held zero-active fence")
        elif mode == "normal":
            if (
                state != "normal"
                or type(generation_after) is not int
                or generation_after < 1
                or result.generation <= generation_after
                or result.active_tasks_known is not True
                or result.accepting_work is not True
            ):
                raise UpdateVerificationError("maintenance resume response did not prove the matching generation")
        else:
            raise UpdateVerificationError("unsupported maintenance transition")
        return result

    def status(self) -> MaintenanceState:
        return self._state(self._call("get_maintenance_status"))

    def begin(self, *, timeout_seconds: int) -> MaintenanceState:
        if type(timeout_seconds) is not int or timeout_seconds < 1 or timeout_seconds > DEFAULT_DRAIN_SECONDS:
            raise UpdateVerificationError("maintenance drain timeout is invalid")
        value = self._call("begin_maintenance", {"timeout_seconds": timeout_seconds})
        return self._transition_state(value, mode="health_only", state="health_only")

    def resume(self, *, generation: int) -> MaintenanceState:
        if type(generation) is not int or generation <= 0:
            raise UpdateVerificationError("maintenance generation is invalid")
        value = self._call("resume_maintenance", {"generation": generation})
        return self._transition_state(
            value,
            mode="normal",
            state="normal",
            generation_after=generation,
        )

    def authenticated_health(self) -> tuple[bool, bool]:
        ping = self._call("ping").get("status") == "ok"
        info = self._call("get_server_info")
        api = isinstance(info, dict) and bool(info)
        return api, ping


class FixedSystemdControl:
    """Root-only system manager access to the three fixed Jarvis service units."""

    def _systemctl(self, *args: str, check: bool = True) -> str:
        result = subprocess.run(
            [str(SYSTEMCTL), *args],
            shell=False,
            check=False,
            capture_output=True,
            text=True,
            timeout=20,
        )
        if check and result.returncode != 0:
            raise UpdateVerificationError("fixed systemd operation failed")
        return result.stdout.strip()

    def preflight(self) -> None:
        if os.geteuid() != 0 or not Path("/run/systemd/system").is_dir() or not SYSTEMCTL.is_file():
            raise UpdateApplyDisabled("apply requires root on a systemd host")
        if self._systemctl("is-system-running") != "running":
            raise UpdateApplyDisabled("systemd manager is not fully running")
        for unit in SYSTEM_UNITS:
            fragment = self._systemctl("show", unit, "--property=FragmentPath", "--value")
            loaded = self._systemctl("show", unit, "--property=LoadState", "--value")
            if fragment != str(UNIT_DIRECTORY / unit) or loaded != "loaded":
                raise UpdateApplyDisabled("a fixed Jarvis system service unit is not preconfigured")
            drop_ins = self._systemctl("show", unit, "--property=DropInPaths", "--value")
            if drop_ins:
                raise UpdateApplyDisabled("fixed Jarvis services may not have unreviewed systemd drop-ins")
            unit_file = UNIT_DIRECTORY / unit
            info = unit_file.lstat()
            if (
                stat.S_ISLNK(info.st_mode)
                or not stat.S_ISREG(info.st_mode)
                or info.st_uid != 0
                or info.st_size > 64 * 1024
                or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
            ):
                raise UpdateApplyDisabled("a fixed Jarvis unit file failed ownership checks")
            try:
                unit_text = unit_file.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                raise UpdateApplyDisabled("a fixed Jarvis unit file could not be inspected") from exc
            if not validate_fixed_unit_text(unit, unit_text):
                raise UpdateApplyDisabled("a fixed Jarvis unit does not launch the pinned installed release")

    def manager_running(self) -> bool:
        """Return a fresh system-manager health observation without side effects."""
        if not Path("/run/systemd/system").is_dir():
            return False
        return self._systemctl("is-system-running", check=False) == "running"

    def active(self, unit: str) -> bool:
        if unit not in SYSTEM_UNITS:
            raise UpdateVerificationError("systemd adapter refused an unapproved service unit")
        return self._systemctl("is-active", unit, check=False) == "active"

    def stop_all(self) -> None:
        for unit in STOP_ORDER:
            self._systemctl("stop", unit)
            self._wait_until_stopped(unit)

    def _wait_until_stopped(self, unit: str) -> None:
        deadline = time.monotonic() + STOP_WAIT_SECONDS
        while True:
            raw = self._systemctl(
                "show",
                unit,
                "--property=ActiveState",
                "--property=MainPID",
                "--value",
                check=False,
            )
            fields = raw.splitlines()
            if len(fields) != 2 or fields[0] not in {"active", "activating", "deactivating", "inactive", "failed"}:
                raise UpdateVerificationError("a fixed Jarvis service stop state could not be verified")
            try:
                main_pid = int(fields[1])
            except ValueError as exc:
                raise UpdateVerificationError("a fixed Jarvis service main process could not be verified") from exc
            if fields[0] == "inactive" and main_pid == 0:
                return
            if time.monotonic() >= deadline:
                raise UpdateVerificationError("a fixed Jarvis service did not fully stop before timeout")
            time.sleep(STOP_POLL_SECONDS)

    def start_all(self) -> None:
        for unit in START_ORDER:
            self._systemctl("start", unit)
            if not self.active(unit):
                raise UpdateVerificationError("a fixed Jarvis service did not start")


class ZstdReleaseInstaller:
    """Install only a complete, offline ``release/`` tree from a signed tar.zst."""

    @staticmethod
    def _safe_relative(name: str) -> PurePosixPath:
        if not isinstance(name, str) or "\\" in name or "\x00" in name:
            raise UpdateVerificationError("release bundle contains an invalid path")
        path = PurePosixPath(name)
        if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
            raise UpdateVerificationError("release bundle path escapes its staging root")
        if not path.parts or path.parts[0] != "release":
            raise UpdateVerificationError("release bundle must contain only a release/ root")
        return PurePosixPath(*path.parts[1:])

    @staticmethod
    def _directory(root: Path, relative: PurePosixPath) -> Path:
        current = root
        for component in relative.parts:
            current = current / component
            try:
                current.mkdir(mode=0o700)
            except FileExistsError:
                info = current.lstat()
                if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                    raise UpdateVerificationError("release bundle parent is not a real directory") from None
        return current

    def install(self, release: VerifiedRelease, release_root: Path) -> Path:
        if not release.artifact_id.endswith(".tar.zst"):
            raise UpdateApplyDisabled("apply requires a complete offline tar.zst release bundle")
        if not ZSTD.is_file() or not os.access(ZSTD, os.X_OK):
            raise UpdateApplyDisabled("fixed zstd decompressor is unavailable")
        artifact_info = release.artifact_path.lstat()
        if (
            stat.S_ISLNK(artifact_info.st_mode)
            or not stat.S_ISREG(artifact_info.st_mode)
            or artifact_info.st_size > MAX_ARTIFACT_BYTES
        ):
            raise UpdateVerificationError("verified release bundle changed type or size")
        artifact_fd = os.open(release.artifact_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            opened = os.fstat(artifact_fd)
            if opened.st_ino != artifact_info.st_ino or opened.st_dev != artifact_info.st_dev:
                raise UpdateVerificationError("verified release bundle changed while opening")
            digest = hashlib.sha256()
            while chunk := os.read(artifact_fd, 1024 * 1024):
                digest.update(chunk)
            if digest.hexdigest() != release.artifact_sha256:
                raise UpdateVerificationError("verified release bundle digest changed before install")
        finally:
            os.close(artifact_fd)
        if release_root.is_symlink() or not release_root.is_dir():
            raise UpdateApplyDisabled("fixed release root is missing or unsafe")
        final = release_root / release.commit
        if final.exists() or final.is_symlink():
            raise UpdateVerificationError("release commit is already staged; refusing to overwrite it")
        temp = Path(tempfile.mkdtemp(prefix=f".stage-{release.commit}-", dir=release_root))
        total = 0
        count = 0
        required: set[str] = set()
        process: subprocess.Popen[bytes] | None = None
        try:
            process = subprocess.Popen(
                [str(ZSTD), "-dc", "--", str(release.artifact_path)],
                shell=False,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                close_fds=True,
            )
            assert process.stdout is not None
            with tarfile.open(fileobj=process.stdout, mode="r|") as archive:
                for member in archive:
                    count += 1
                    if count > MAX_BUNDLE_FILES:
                        raise UpdateVerificationError("release bundle contains too many members")
                    relative = self._safe_relative(member.name)
                    if not relative.parts:
                        if not member.isdir():
                            raise UpdateVerificationError("release bundle root must be a directory")
                        continue
                    if not (member.isdir() or member.isfile()) or member.issym() or member.islnk():
                        raise UpdateVerificationError("release bundle contains a link or special file")
                    destination = temp.joinpath(*relative.parts)
                    if member.isdir():
                        self._directory(temp, relative)
                        continue
                    if member.size < 0 or member.size > MAX_ARTIFACT_BYTES:
                        raise UpdateVerificationError("release bundle file size is invalid")
                    total += member.size
                    if total > MAX_BUNDLE_UNPACKED:
                        raise UpdateVerificationError("release bundle unpacked size exceeds its limit")
                    self._directory(temp, relative.parent)
                    source = archive.extractfile(member)
                    if source is None:
                        raise UpdateVerificationError("release bundle member could not be read")
                    file_fd = os.open(
                        destination,
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                        0o600,
                    )
                    try:
                        remaining = member.size
                        while remaining:
                            chunk = source.read(min(1024 * 1024, remaining))
                            if not chunk:
                                raise UpdateVerificationError("release bundle member was truncated")
                            _write_all(file_fd, chunk)
                            remaining -= len(chunk)
                        executable = bool(member.mode & 0o111)
                        os.fchmod(file_fd, 0o555 if executable else 0o444)
                        os.fsync(file_fd)
                    finally:
                        os.close(file_fd)
                        source.close()
                    required.add("/".join(relative.parts))
            if process.wait(timeout=30) != 0:
                raise UpdateVerificationError("fixed zstd decompressor rejected the release bundle")
            launcher = ".venv/bin/jarvis-core"
            python = ".venv/bin/python"
            if launcher not in required or python not in required or "src/jarvis_core/__init__.py" not in required:
                raise UpdateVerificationError("release bundle is missing its fixed application layout")
            for root, dirs, _files in os.walk(temp, topdown=False, followlinks=False):
                for name in dirs:
                    path = Path(root) / name
                    info = path.lstat()
                    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                        raise UpdateVerificationError("release bundle contains an unsafe directory")
                    os.chmod(path, 0o555)
                os.chmod(root, 0o555)
            os.rename(temp, final)
            directory_fd = os.open(release_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
            return final
        except Exception:
            if process is not None and process.poll() is None:
                process.kill()
                process.wait(timeout=5)
            shutil.rmtree(temp, ignore_errors=True)
            raise


class FixedTargetFilesystem:
    """Fixed-path backup, restore, immutable install, and atomic link switch."""

    def __init__(self, paths: TargetPaths, *, owner_uid: int):
        self.paths = paths
        self.owner_uid = owner_uid
        self.installer = ZstdReleaseInstaller()

    @staticmethod
    def _regular(path: Path, *, max_bytes: int) -> os.stat_result:
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise UpdateVerificationError("fixed update input is not a regular non-link file")
        if info.st_size > max_bytes or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise UpdateVerificationError("fixed update input failed size or permissions checks")
        return info

    @staticmethod
    def _copy_file(source: Path, destination: Path, *, mode: int, uid: int, gid: int) -> None:
        source_info = FixedTargetFilesystem._regular(source, max_bytes=MAX_CONFIG_BYTES)
        source_fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        temp = destination.with_name(f".{destination.name}.{os.getpid()}.tmp")
        try:
            opened = os.fstat(source_fd)
            if opened.st_ino != source_info.st_ino or opened.st_dev != source_info.st_dev:
                raise UpdateVerificationError("fixed update input changed while opening")
            dest_fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            try:
                while chunk := os.read(source_fd, 1024 * 1024):
                    _write_all(dest_fd, chunk)
                os.fchown(dest_fd, uid, gid)
                os.fchmod(dest_fd, mode)
                os.fsync(dest_fd)
            finally:
                os.close(dest_fd)
            os.replace(temp, destination)
            parent_fd = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
            try:
                os.fsync(parent_fd)
            finally:
                os.close(parent_fd)
        finally:
            os.close(source_fd)
            with suppress(FileNotFoundError):
                temp.unlink()

    def current_commit(self) -> str:
        info = self.paths.current_link.lstat()
        if not stat.S_ISLNK(info.st_mode):
            raise UpdateVerificationError("fixed active release path is not a symlink")
        target = os.readlink(self.paths.current_link)
        expected_parent = self.paths.release_root.name
        parts = PurePosixPath(target).parts
        if len(parts) != 2 or parts[0] != expected_parent or len(parts[1]) != 40:
            raise UpdateVerificationError("active release symlink does not point into the fixed release root")
        commit = parts[1]
        if any(c not in "0123456789abcdef" for c in commit):
            raise UpdateVerificationError("active release symlink has an invalid commit")
        if not (self.paths.release_root / commit).is_dir():
            raise UpdateVerificationError("active release target is missing")
        return commit

    def backup(self, update_id: str) -> Path:
        if not APPROVAL_ID_RE.fullmatch(update_id):
            raise UpdateVerificationError("update id is invalid for a backup path")
        root = self.paths.backup_root / update_id
        root.mkdir(mode=0o700)
        self.paths.backup_root.chmod(0o700)
        db_backup = root / "jarvis.db"
        source_info = self._regular(self.paths.database, max_bytes=MAX_DB_BYTES)
        with sqlite3.connect(f"file:{self.paths.database}?mode=ro", uri=True) as source:
            with sqlite3.connect(db_backup) as destination:
                source.backup(destination)
                integrity = destination.execute("PRAGMA integrity_check").fetchone()[0]
            if integrity != "ok":
                raise UpdateVerificationError("SQLite backup integrity check failed")
        os.chown(db_backup, source_info.st_uid, source_info.st_gid)
        os.chmod(db_backup, stat.S_IMODE(source_info.st_mode))
        key_info = self._regular(self.paths.encryption_key, max_bytes=MAX_KEY_BYTES)
        config_info = self._regular(self.paths.service_config, max_bytes=MAX_CONFIG_BYTES)
        self._copy_file(
            self.paths.encryption_key,
            root / "secrets.key",
            mode=stat.S_IMODE(key_info.st_mode),
            uid=key_info.st_uid,
            gid=key_info.st_gid,
        )
        self._copy_file(
            self.paths.service_config,
            root / "jarvis.env",
            mode=stat.S_IMODE(config_info.st_mode),
            uid=config_info.st_uid,
            gid=config_info.st_gid,
        )
        records = {}
        for name in ("jarvis.db", "secrets.key", "jarvis.env"):
            path = root / name
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            info = path.stat()
            records[name] = {
                "sha256": digest,
                "uid": info.st_uid,
                "gid": info.st_gid,
                "mode": stat.S_IMODE(info.st_mode),
            }
        metadata = {"schema_version": 1, "update_id": update_id, "files": records}
        encoded = json.dumps(metadata, sort_keys=True, separators=(",", ":")).encode()
        metadata_path = root / "backup.json"
        fd = os.open(metadata_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o400)
        try:
            _write_all(fd, encoded)
            os.fsync(fd)
        finally:
            os.close(fd)
        self._fsync_dir(root)
        self._fsync_dir(self.paths.backup_root)
        return root

    def install(self, release: VerifiedRelease) -> Path:
        return self.installer.install(release, self.paths.release_root)

    def switch(self, commit: str) -> None:
        if len(commit) != 40 or any(c not in "0123456789abcdef" for c in commit):
            raise UpdateVerificationError("release switch commit is invalid")
        target = self.paths.release_root / commit
        if target.is_symlink() or not target.is_dir():
            raise UpdateVerificationError("release switch target is not a fixed real directory")
        temp = self.paths.current_link.with_name(f".{self.paths.current_link.name}.{os.getpid()}.new")
        with suppress(FileNotFoundError):
            temp.unlink()
        os.symlink(f"{self.paths.release_root.name}/{commit}", temp)
        os.replace(temp, self.paths.current_link)
        self._fsync_dir(self.paths.current_link.parent)

    def restore(self, backup_root: Path) -> None:
        info = self._regular(backup_root / "backup.json", max_bytes=16 * 1024)
        if info.st_mode & stat.S_IWUSR:
            raise UpdateVerificationError("backup metadata is not immutable")
        metadata = _decode_object((backup_root / "backup.json").read_bytes(), label="update backup metadata")
        _exact_fields(metadata, {"schema_version", "update_id", "files"}, "update backup metadata")
        if metadata["schema_version"] != 1 or not isinstance(metadata["files"], dict):
            raise UpdateVerificationError("update backup metadata is invalid")
        expected_names = {"jarvis.db", "secrets.key", "jarvis.env"}
        _exact_fields(metadata["files"], expected_names, "update backup files")
        for name, _destination, limit in (
            ("jarvis.db", self.paths.database, MAX_DB_BYTES),
            ("secrets.key", self.paths.encryption_key, MAX_KEY_BYTES),
            ("jarvis.env", self.paths.service_config, MAX_CONFIG_BYTES),
        ):
            backup_file = backup_root / name
            source_info = self._regular(backup_file, max_bytes=limit)
            raw = backup_file.read_bytes()
            item = metadata["files"][name]
            _exact_fields(item, {"sha256", "uid", "gid", "mode"}, f"backup metadata {name}")
            if (
                hashlib.sha256(raw).hexdigest() != item["sha256"]
                or source_info.st_uid != item["uid"]
                or source_info.st_gid != item["gid"]
                or stat.S_IMODE(source_info.st_mode) != item["mode"]
            ):
                raise UpdateVerificationError("update backup file failed digest or ownership validation")
        with sqlite3.connect(f"file:{backup_root / 'jarvis.db'}?mode=ro", uri=True) as source:
            if source.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise UpdateVerificationError("database backup is corrupt")
        for sidecar in (Path(f"{self.paths.database}-wal"), Path(f"{self.paths.database}-shm")):
            with suppress(FileNotFoundError):
                side_info = sidecar.lstat()
                if stat.S_ISLNK(side_info.st_mode) or not stat.S_ISREG(side_info.st_mode):
                    raise UpdateVerificationError("SQLite sidecar is not a regular file")
                sidecar.unlink()
        db_temp = self.paths.database.with_name(f".{self.paths.database.name}.{os.getpid()}.restore")
        with sqlite3.connect(backup_root / "jarvis.db") as source, sqlite3.connect(db_temp) as destination:
            source.backup(destination)
            if destination.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise UpdateVerificationError("restored SQLite integrity check failed")
        db_meta = metadata["files"]["jarvis.db"]
        os.chown(db_temp, db_meta["uid"], db_meta["gid"])
        os.chmod(db_temp, db_meta["mode"])
        os.replace(db_temp, self.paths.database)
        for name, destination in (
            ("secrets.key", self.paths.encryption_key),
            ("jarvis.env", self.paths.service_config),
        ):
            item = metadata["files"][name]
            self._copy_file(
                backup_root / name,
                destination,
                mode=item["mode"],
                uid=item["uid"],
                gid=item["gid"],
            )
        self._fsync_dir(self.paths.database.parent)

    @staticmethod
    def _fsync_dir(path: Path) -> None:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


@dataclass(frozen=True)
class ApplyResult:
    status: str
    commit: str
    rollback: str
    reason: str | None = None


class ApplyTarget(Protocol):
    def preflight(self) -> None: ...

    def initial_release(self) -> str: ...

    def status(self) -> MaintenanceState: ...

    def begin_drain(self, timeout_seconds: int) -> MaintenanceState: ...

    def stop_services(self) -> None: ...

    def backup(self, update_id: str) -> Path: ...

    def install(self, release: VerifiedRelease) -> Path: ...

    def switch(self, commit: str) -> None: ...

    def start_services(self) -> None: ...

    def health(self, generation: int) -> ApplyHealth: ...

    def restore(self, previous_commit: str, backup: Path) -> None: ...

    def resume(self, generation: int) -> MaintenanceState: ...

    def record_progress(self, release: VerifiedRelease, phase: str, generation: int, backup_id: str | None) -> None: ...

    def record_outcome(self, outcome: TerminalOutcome) -> None: ...

    def apply_lock(self): ...


class FixedSystemApplyTarget:
    """Owner-configured fixed-path target; construction alone never authorizes apply."""

    def __init__(
        self,
        token_source: MaintenanceTokenSource,
        *,
        operator_config: OwnerApplyConfig,
    ):
        if operator_config.config_path != OPERATOR_CONFIG or operator_config.owner_uid != 0:
            raise UpdateApplyDisabled("fixed system target requires the root-owned operator config")
        self.paths = TargetPaths.system()
        self.owner_uid = 0
        self.operator_config = operator_config
        self.systemd = FixedSystemdControl()
        self.maintenance = FixedLocalMaintenanceControl(token_source)
        self.files = FixedTargetFilesystem(self.paths, owner_uid=self.owner_uid)

    def preflight(self) -> None:
        if os.geteuid() != self.owner_uid:
            raise UpdateApplyDisabled("apply target requires its fixed trusted owner")
        try:
            verify_current_owner_config(self.operator_config)
        except UpdateVerificationError as exc:
            raise UpdateApplyDisabled("owner apply authorization changed or failed validation") from exc
        self.systemd.preflight()
        for directory in (
            self.paths.release_root,
            self.paths.current_link.parent,
            self.paths.database.parent,
            self.paths.encryption_key.parent,
            self.paths.service_config.parent,
            self.paths.backup_root,
            self.paths.journal_root,
            self.paths.terminal_outbox,
        ):
            _check_fixed_directory_chain(directory, owner_uid=self.owner_uid)
        outbox_info = self.paths.terminal_outbox.lstat()
        reader_gid = approved_outbox_reader_gid()
        if outbox_info.st_gid != reader_gid or stat.S_IMODE(outbox_info.st_mode) != 0o750:
            raise UpdateApplyDisabled("fixed update outbox lacks the approved group-read boundary")
        try:
            DurableOutcomeOutbox(
                self.paths.terminal_outbox,
                owner_uid=self.owner_uid,
                reader_gid=reader_gid,
            ).preflight()
        except UpdateVerificationError as exc:
            raise UpdateApplyDisabled("fixed update outbox failed preflight checks") from exc

    def initial_release(self) -> str:
        return self.files.current_commit()

    def status(self) -> MaintenanceState:
        return self.maintenance.status()

    def begin_drain(self, timeout_seconds: int) -> MaintenanceState:
        return self.maintenance.begin(timeout_seconds=timeout_seconds)

    def stop_services(self) -> None:
        self.systemd.stop_all()

    def backup(self, update_id: str) -> Path:
        return self.files.backup(update_id)

    def install(self, release: VerifiedRelease) -> Path:
        return self.files.install(release)

    def switch(self, commit: str) -> None:
        self.files.switch(commit)

    def start_services(self) -> None:
        self.systemd.start_all()

    def health(self, generation: int) -> ApplyHealth:
        state = self.status()
        manager_running = True
        if isinstance(self.systemd, FixedSystemdControl):
            manager_running = self.systemd.manager_running()
        try:
            with sqlite3.connect(f"file:{self.paths.database}?mode=ro", uri=True) as db:
                database_ok = db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        except (OSError, sqlite3.Error):
            database_ok = False
        api_ok, mcp_ok = self.maintenance.authenticated_health()
        fence_held = ApplyAdapter._matches_held_fence(state, generation)
        return ApplyHealth(
            database=database_ok and manager_running,
            api=api_ok,
            mcp=mcp_ok,
            supervisor=self.systemd.active(SYSTEM_UNITS[1]),
            worker=self.systemd.active(SYSTEM_UNITS[2]),
            fence_held=fence_held,
            known=state.state == "observed",
            degraded=not manager_running or state.mode in {"error", "unknown"},
        )

    def restore(self, previous_commit: str, backup: Path) -> None:
        self.files.switch(previous_commit)
        self.files.restore(backup)

    def resume(self, generation: int) -> MaintenanceState:
        return self.maintenance.resume(generation=generation)

    def record_progress(self, release, phase: str, generation: int, backup_id: str | None) -> None:
        self._journal(release, phase, generation, backup_id)

    def record_outcome(self, outcome: TerminalOutcome) -> None:
        DurableOutcomeOutbox(
            self.paths.terminal_outbox,
            owner_uid=self.owner_uid,
            reader_gid=approved_outbox_reader_gid(),
        ).record(outcome)

    @contextmanager
    def apply_lock(self):
        _check_fixed_directory_chain(self.paths.journal_root, owner_uid=self.owner_uid)
        lock_path = self.paths.journal_root / "apply.lock"
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != self.owner_uid
                or info.st_nlink != 1
                or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
            ):
                raise UpdateApplyDisabled("fixed apply lock failed ownership checks")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise UpdateVerificationError("another apply transaction is active") from exc
            yield
        finally:
            os.close(fd)

    def _journal(self, release, phase: str, generation: int, backup_id: str | None) -> None:
        if not APPROVAL_ID_RE.fullmatch(release.approval_id):
            raise UpdateVerificationError("update id is invalid for a journal path")
        allowed = {
            "draining",
            "health_only",
            "backup_complete",
            "candidate_switched",
            "health_passed",
            "resume_requested",
            "resumed",
            "rollback_requested",
            "database_restored",
            "rollback_resume_requested",
            "rolled_back",
        }
        if phase not in allowed or type(generation) is not int or generation < 0:
            raise UpdateVerificationError("updater progress state is invalid")
        root = self.paths.journal_root
        info = root.lstat()
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode) or info.st_uid != self.owner_uid:
            raise UpdateVerificationError("fixed updater journal root failed ownership checks")
        path = root / f"{release.approval_id}.json"
        record = {
            "schema_version": 1,
            "update_id": release.approval_id,
            "commit": release.commit,
            "phase": phase,
            "generation": generation,
            "backup_id": backup_id,
            "updated_at": ApplyAdapter._timestamp(datetime.now(timezone.utc)),
        }
        temp = root / f".{release.approval_id}.{os.getpid()}.tmp"
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            data = json.dumps(record, sort_keys=True, separators=(",", ":")).encode()
            _write_all(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temp, path)
        FixedTargetFilesystem._fsync_dir(root)


def _check_fixed_directory_chain(path: Path, *, owner_uid: int) -> None:
    """Require every existing component to be a non-writable real directory."""
    if not path.is_absolute():
        raise UpdateApplyDisabled("fixed target path is not absolute")
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current = current / part
        try:
            info = current.lstat()
        except OSError as exc:
            raise UpdateApplyDisabled("a fixed target directory is unavailable") from exc
        if (
            stat.S_ISLNK(info.st_mode)
            or not stat.S_ISDIR(info.st_mode)
            or info.st_uid != owner_uid
            or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
        ):
            raise UpdateApplyDisabled("a fixed target directory failed ownership checks")


class ApplyAdapter:
    """One-time signed release transaction. No apply command is exposed by default."""

    def __init__(
        self,
        verifier,
        replay_ledger,
        target: ApplyTarget,
        *,
        enabled: bool = False,
        disposable_target_confirmed: bool = False,
        operator_authorized: bool = False,
        clock: Callable[[], datetime] | None = None,
    ):
        self.verifier = verifier
        self.replay_ledger = replay_ledger
        self.target = target
        self.enabled = enabled
        self.explicitly_authorized = disposable_target_confirmed or operator_authorized
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    @staticmethod
    def _matches_held_fence(state: MaintenanceState, generation: int) -> bool:
        return (
            isinstance(state, MaintenanceState)
            and state.mode == "health_only"
            and state.generation == generation
            and state.active_tasks_known is True
            and state.active == 0
            and state.accepting_work is False
            and state.state == "observed"
        )

    @staticmethod
    def _timestamp(value: datetime) -> str:
        if value.tzinfo is None:
            raise UpdateVerificationError("apply clock must be timezone-aware")
        return value.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")

    def _outcome(
        self,
        release: VerifiedRelease,
        *,
        status: str,
        rollback: str,
        started_at: str,
        health: ApplyHealth | None,
    ) -> TerminalOutcome:
        finished = self._timestamp(self.clock())
        health_fields = (
            health.outcome_fields()
            if health
            else {
                "database": False,
                "api": False,
                "mcp": False,
                "supervisor": False,
                "worker": False,
            }
        )
        return TerminalOutcome.from_mapping(
            {
                "schema_version": 1,
                "update_id": release.approval_id,
                "commit": release.commit,
                "status": status,
                "timestamps": {"started_at": started_at, "completed_at": finished},
                "health": health_fields,
                "rollback": rollback,
            }
        )

    def _record_terminal(self, release, *, status, rollback, started_at, health, reason=None) -> ApplyResult:
        try:
            self.target.record_outcome(
                self._outcome(
                    release,
                    status=status,
                    rollback=rollback,
                    started_at=started_at,
                    health=health,
                )
            )
        except Exception:
            return ApplyResult("manual_recovery", release.commit, rollback, "durable outcome write failed")
        return ApplyResult(status, release.commit, rollback, reason)

    def apply(self, stage_id: str) -> ApplyResult:
        if not self.enabled or not self.explicitly_authorized:
            raise UpdateApplyDisabled(
                "operator apply is disabled without explicit owner or disposable-fixture authorization"
            )
        with self.target.apply_lock():
            return self._apply_locked(stage_id)

    def _apply_locked(self, stage_id: str) -> ApplyResult:
        self.target.preflight()
        release = self.verifier.verify(stage_id)
        self.replay_ledger.consume(
            release.approval_id,
            consumed_at=self._timestamp(self.clock()),
        )
        started_at = self._timestamp(self.clock())
        previous_commit = self.target.initial_release()
        try:
            initial = self.target.status()
        except Exception:
            return self._record_terminal(
                release,
                status="manual_recovery",
                rollback="not_attempted",
                started_at=started_at,
                health=None,
                reason="initial maintenance status unavailable",
            )
        if (
            initial.mode != "normal"
            or initial.state != "observed"
            or not initial.active_tasks_known
            or initial.accepting_work is not True
        ):
            return self._record_terminal(
                release,
                status="manual_recovery",
                rollback="not_attempted",
                started_at=started_at,
                health=None,
                reason="initial maintenance state is not known normal",
            )
        self.target.record_progress(release, "draining", initial.generation, None)
        deadline = time.monotonic() + DEFAULT_DRAIN_SECONDS
        fenced: MaintenanceState | None = None
        while time.monotonic() < deadline:
            try:
                fenced = self.target.begin_drain(min(60, max(1, int(deadline - time.monotonic()))))
            except Exception:
                fenced = None
            if (
                fenced is not None
                and fenced.generation > initial.generation
                and self._matches_held_fence(fenced, fenced.generation)
            ):
                break
            if fenced is None or fenced.mode in {"error", "unknown", "normal"}:
                break
        if (
            fenced is None
            or fenced.generation <= initial.generation
            or not self._matches_held_fence(fenced, fenced.generation)
        ):
            return self._record_terminal(
                release,
                status="manual_recovery",
                rollback="not_attempted",
                started_at=started_at,
                health=None,
                reason="server-side drain did not prove a closed zero-active fence",
            )
        generation = fenced.generation
        self.target.record_progress(release, "health_only", generation, None)
        backup: Path | None = None
        candidate_switched = False
        commit_attempted = False
        services_may_be_stopped = False
        health: ApplyHealth | None = None
        try:
            services_may_be_stopped = True
            self.target.stop_services()
            backup = self.target.backup(release.approval_id)
            self.target.record_progress(release, "backup_complete", generation, release.approval_id)
            self.target.install(release)
            self.target.switch(release.commit)
            candidate_switched = True
            self.target.record_progress(release, "candidate_switched", generation, release.approval_id)
            self.target.start_services()
            health = self.target.health(generation)
            if health.healthy:
                self.target.record_progress(release, "health_passed", generation, release.approval_id)
                current = self.target.status()
                if not self._matches_held_fence(current, generation):
                    return self._record_terminal(
                        release,
                        status="manual_recovery",
                        rollback="not_attempted",
                        started_at=started_at,
                        health=health,
                        reason="fence changed before resume",
                    )
                self.target.record_progress(release, "resume_requested", generation, release.approval_id)
                commit_attempted = True
                resumed = self.target.resume(generation)
                if resumed.mode != "normal" or resumed.generation <= generation or resumed.state != "observed":
                    return self._record_terminal(
                        release,
                        status="manual_recovery",
                        rollback="not_attempted",
                        started_at=started_at,
                        health=health,
                        reason="resume result is unknown or did not commit",
                    )
                self.target.record_progress(release, "resumed", resumed.generation, release.approval_id)
                return self._record_terminal(
                    release,
                    status="succeeded",
                    rollback="not_needed",
                    started_at=started_at,
                    health=health,
                )

            # A degraded/unknown target or any attempted resume is never auto-rolled back.
            if health.degraded or not health.known or commit_attempted or backup is None:
                return self._record_terminal(
                    release,
                    status="manual_recovery",
                    rollback="not_attempted",
                    started_at=started_at,
                    health=health,
                    reason="candidate health is degraded or unknown",
                )
            fresh = self.target.status()
            if not self._matches_held_fence(fresh, generation):
                return self._record_terminal(
                    release,
                    status="manual_recovery",
                    rollback="not_attempted",
                    started_at=started_at,
                    health=health,
                    reason="fresh fence evidence does not authorize rollback",
                )
            self.target.record_progress(release, "rollback_requested", generation, release.approval_id)
            # The fresh MCP fence check above is the final remote observation.
            # The fixed production stop operation below confirms all three
            # writer-capable units are inactive; the MCP status endpoint itself
            # is unavailable once jarvis-core.service has stopped, so do not
            # attempt another RPC between stopping services and restoring the
            # database.
            self.target.stop_services()
            self.target.switch(previous_commit)
            self.target.restore(previous_commit, backup)
            self.target.record_progress(release, "database_restored", generation, release.approval_id)
            self.target.start_services()
            restored_health = self.target.health(generation)
            if restored_health.degraded or not restored_health.known or not restored_health.healthy:
                return self._record_terminal(
                    release,
                    status="manual_recovery",
                    rollback="completed",
                    started_at=started_at,
                    health=restored_health,
                    reason="restored release health is not fully confirmed",
                )
            fresh_before_resume = self.target.status()
            if not self._matches_held_fence(fresh_before_resume, generation):
                return self._record_terminal(
                    release,
                    status="manual_recovery",
                    rollback="completed",
                    started_at=started_at,
                    health=restored_health,
                    reason="fence changed after restore; manual recovery required",
                )
            self.target.record_progress(release, "rollback_resume_requested", generation, release.approval_id)
            commit_attempted = True
            resumed = self.target.resume(generation)
            if resumed.mode != "normal" or resumed.generation <= generation or resumed.state != "observed":
                return self._record_terminal(
                    release,
                    status="manual_recovery",
                    rollback="completed",
                    started_at=started_at,
                    health=restored_health,
                    reason="rollback resume result is unknown",
                )
            self.target.record_progress(release, "rolled_back", resumed.generation, release.approval_id)
            return self._record_terminal(
                release,
                status="rolled_back",
                rollback="completed",
                started_at=started_at,
                health=restored_health,
            )
        except Exception as exc:
            # Once resume has been attempted, a lost response is a commit-unknown
            # condition. Never restore a database after that boundary.
            if commit_attempted:
                return self._record_terminal(
                    release,
                    status="manual_recovery",
                    rollback="not_attempted",
                    started_at=started_at,
                    health=health,
                    reason=type(exc).__name__,
                )
            if not candidate_switched and services_may_be_stopped:
                try:
                    current = self.target.status()
                    if not self._matches_held_fence(current, generation):
                        raise UpdateVerificationError("fence evidence lost before pre-switch recovery")
                    self.target.start_services()
                    restored_health = self.target.health(generation)
                    current = self.target.status()
                    if restored_health.healthy and self._matches_held_fence(current, generation):
                        self.target.record_progress(release, "resume_requested", generation, release.approval_id)
                        resumed = self.target.resume(generation)
                        if resumed.mode == "normal" and resumed.generation > generation and resumed.state == "observed":
                            self.target.record_progress(release, "resumed", resumed.generation, release.approval_id)
                            return self._record_terminal(
                                release,
                                status="manual_recovery",
                                rollback="not_attempted",
                                started_at=started_at,
                                health=restored_health,
                                reason="candidate failed before switch; prior release resumed",
                            )
                except Exception:
                    pass
                return self._record_terminal(
                    release,
                    status="manual_recovery",
                    rollback="not_attempted",
                    started_at=started_at,
                    health=health,
                    reason="pre-switch recovery could not be fully confirmed",
                )
            if backup is None or not candidate_switched:
                return self._record_terminal(
                    release,
                    status="manual_recovery",
                    rollback="not_attempted",
                    started_at=started_at,
                    health=health,
                    reason=type(exc).__name__,
                )
            try:
                current = self.target.status()
            except Exception:
                current = None
            if current is None or not self._matches_held_fence(current, generation):
                return self._record_terminal(
                    release,
                    status="manual_recovery",
                    rollback="not_attempted",
                    started_at=started_at,
                    health=health,
                    reason="fence evidence lost; database rollback forbidden",
                )
            return self._record_terminal(
                release,
                status="manual_recovery",
                rollback="not_attempted",
                started_at=started_at,
                health=health,
                reason="apply step failed; operator must inspect before retry",
            )
