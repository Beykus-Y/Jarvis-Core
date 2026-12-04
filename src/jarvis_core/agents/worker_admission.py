"""Short-lived admission leases, worker state and fail-closed cgroup checks."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path, PurePosixPath
from typing import Any

from ..timeutil import isoformat, parse_iso, utcnow
from .util import secure_read_json
from .worker_protocol import atomic_write_json

DEFAULT_CAPACITY = 1
MAX_CAPACITY = 4
LEASE_SECONDS = 30
LEASE_REFRESH_SECONDS = 10
LEASE_FILENAME = "worker-capacity.json"
STATE_FILENAME = "worker-state.json"
MAX_CPU_MILLI = 2000
MAX_MEMORY_BYTES = 2 * 1024**3
SYSTEM_SLICE = PurePosixPath("/system.slice/jarvisworkers.slice")
_SAFE_TASK_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_STATE_FIELDS = {
    "phase",
    "heartbeat_at",
    "capacity",
    "capacity_reason",
    "active_count",
    "active_task_ids",
    "queued_count",
    "queued_task_ids",
}
_CAPACITY_REASONS = {
    "single_slot",
    "lease_invalid",
    "lease_expired",
    "lease_valid",
    "cgroup_ok",
    "cgroup_unavailable",
    "cgroup_malformed",
    "cgroup_wrong_slice",
    "cgroup_cpu_unlimited",
    "cgroup_cpu_over_budget",
    "cgroup_memory_unlimited",
    "cgroup_memory_over_budget",
}


@dataclass(frozen=True)
class CgroupGate:
    allowed: bool
    reason: str


def write_capacity_lease(root: Path, capacity: int, *, ttl_seconds: int = LEASE_SECONDS) -> None:
    if type(capacity) is not int or not DEFAULT_CAPACITY <= capacity <= MAX_CAPACITY:
        raise ValueError("capacity must be an integer from 1 to 4")
    if type(ttl_seconds) is not int or not 1 <= ttl_seconds <= LEASE_SECONDS:
        raise ValueError("lease ttl is outside the supported range")
    expires_at = isoformat(utcnow() + timedelta(seconds=ttl_seconds))
    atomic_write_json(
        root / LEASE_FILENAME,
        {"capacity": capacity, "expires_at": expires_at},
        root=root,
        mode=0o640,
    )


def read_capacity_lease(
    root: Path,
    *,
    maximum: int,
    allowed_uids: set[int],
    now: float | None = None,
) -> int:
    """Read a control-owned lease; any malformed or stale value fails closed."""

    return read_capacity_lease_details(root, maximum=maximum, allowed_uids=allowed_uids, now=now)[0]


def read_capacity_lease_details(
    root: Path,
    *,
    maximum: int,
    allowed_uids: set[int],
    now: float | None = None,
) -> tuple[int, str]:
    """Return effective requested capacity plus a sanitized lease reason."""

    if not _safe_root(root):
        return DEFAULT_CAPACITY, "lease_invalid"
    value = secure_read_json(root, root / LEASE_FILENAME, allowed_uids=allowed_uids, max_bytes=4096)
    if not value or set(value) != {"capacity", "expires_at"}:
        return DEFAULT_CAPACITY, "lease_invalid"
    capacity = value.get("capacity")
    if type(capacity) is not int or not DEFAULT_CAPACITY <= capacity <= min(MAX_CAPACITY, maximum):
        return DEFAULT_CAPACITY, "lease_invalid"
    expires = _timestamp(value.get("expires_at"), now=now, max_future=LEASE_SECONDS + 5, max_age=None)
    if expires is None:
        return DEFAULT_CAPACITY, "lease_invalid"
    if expires <= (time.time() if now is None else now):
        return DEFAULT_CAPACITY, "lease_expired"
    if capacity == DEFAULT_CAPACITY:
        return DEFAULT_CAPACITY, "single_slot"
    return capacity, "lease_valid"


def write_worker_state(root: Path, state: dict[str, Any]) -> None:
    atomic_write_json(root / STATE_FILENAME, state, root=root, mode=0o640)


def read_worker_state(root: Path, *, allowed_uids: set[int]) -> dict[str, Any] | None:
    if not _safe_root(root):
        return None
    value = secure_read_json(root, root / STATE_FILENAME, allowed_uids=allowed_uids, max_bytes=16 * 1024)
    if not value or set(value) != _STATE_FIELDS:
        return None
    if value.get("phase") not in {"running", "draining", "stopped"}:
        return None
    if value.get("capacity_reason") not in _CAPACITY_REASONS:
        return None
    stamp = _timestamp(value.get("heartbeat_at"), max_future=5, max_age=120)
    if stamp is None:
        return None
    capacity = value.get("capacity")
    if type(capacity) is not int or not 1 <= capacity <= MAX_CAPACITY:
        return None
    for name in ("active_count", "queued_count"):
        count = value.get(name)
        if type(count) is not int or not 0 <= count <= 100_000:
            return None
    for ids_name, count_name in (("active_task_ids", "active_count"), ("queued_task_ids", "queued_count")):
        ids = value.get(ids_name)
        if (
            not isinstance(ids, list)
            or len(ids) != value[count_name]
            or any(not isinstance(task_id, str) or not _SAFE_TASK_ID.fullmatch(task_id) for task_id in ids)
            or len(set(ids)) != len(ids)
        ):
            return None
    if set(value["active_task_ids"]) & set(value["queued_task_ids"]):
        return None
    return value


def check_system_worker_cgroup(
    *,
    cgroup_text: str | None = None,
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    max_cpu_milli: int = MAX_CPU_MILLI,
    max_memory_bytes: int = MAX_MEMORY_BYTES,
) -> CgroupGate:
    """Confirm the worker is under the system slice with its shared hard caps.

    The result contains only a stable reason code; host paths are never returned.
    Inputs are injectable for tests. A child may have looser per-service limits:
    the required slice ancestor remains the effective shared upper bound.
    """

    if cgroup_text is None:
        try:
            cgroup_text = Path("/proc/self/cgroup").read_text(encoding="ascii")
        except OSError:
            return CgroupGate(False, "cgroup_unavailable")
    entries = [line.split(":", 2) for line in cgroup_text.splitlines()]
    unified = [entry[2] for entry in entries if len(entry) == 3 and entry[0] == "0" and entry[1] == ""]
    if len(entries) != 1 or len(unified) != 1:
        return CgroupGate(False, "cgroup_malformed")
    try:
        process_path = PurePosixPath(unified[0])
        if not process_path.is_absolute() or ".." in process_path.parts or str(process_path) != unified[0]:
            return CgroupGate(False, "cgroup_malformed")
        relative = process_path.relative_to(SYSTEM_SLICE)
    except (ValueError, TypeError):
        return CgroupGate(False, "cgroup_wrong_slice")
    if not relative.parts:
        return CgroupGate(False, "cgroup_wrong_slice")

    mount_root = cgroup_root.resolve()
    if not (mount_root / "cgroup.controllers").is_file():
        return CgroupGate(False, "cgroup_unavailable")
    slice_dir = mount_root.joinpath(*SYSTEM_SLICE.parts[1:])
    if not slice_dir.is_dir():
        return CgroupGate(False, "cgroup_unavailable")
    process_dir = slice_dir.joinpath(*relative.parts)
    if not process_dir.is_dir():
        return CgroupGate(False, "cgroup_unavailable")
    cpu = _read_cpu_limit(slice_dir / "cpu.max")
    if cpu is None:
        return CgroupGate(False, "cgroup_malformed")
    if cpu == "max":
        return CgroupGate(False, "cgroup_cpu_unlimited")
    quota, period = cpu
    if quota * 1000 > max_cpu_milli * period:
        return CgroupGate(False, "cgroup_cpu_over_budget")
    memory = _read_memory_limit(slice_dir / "memory.max")
    if memory is None:
        return CgroupGate(False, "cgroup_malformed")
    if memory == "max":
        return CgroupGate(False, "cgroup_memory_unlimited")
    if memory > max_memory_bytes:
        return CgroupGate(False, "cgroup_memory_over_budget")
    return CgroupGate(True, "cgroup_ok")


def _read_cpu_limit(path: Path) -> tuple[int, int] | str | None:
    try:
        values = path.read_text(encoding="ascii").split()
        if len(values) != 2 or values[1] == "0":
            return None
        if values[0] == "max":
            return "max"
        quota, period = int(values[0]), int(values[1])
        if quota <= 0 or period <= 0:
            return None
        return quota, period
    except (OSError, ValueError):
        return None


def _read_memory_limit(path: Path) -> int | str | None:
    try:
        value = path.read_text(encoding="ascii").strip()
        if value == "max":
            return "max"
        result = int(value)
        return result if result > 0 else None
    except (OSError, ValueError):
        return None


def _timestamp(value: Any, *, now: float | None = None, max_future: float, max_age: float | None) -> float | None:
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        parsed = parse_iso(value)
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            return None
        stamp = parsed.timestamp()
    except (ValueError, OverflowError):
        return None
    current = time.time() if now is None else now
    if stamp > current + max_future or (max_age is not None and current - stamp > max_age):
        return None
    return stamp


def _safe_root(root: Path) -> bool:
    try:
        info = root.lstat()
    except OSError:
        return False
    return root.is_absolute() and not root.is_symlink() and info.st_mode & 0o170000 == 0o040000
