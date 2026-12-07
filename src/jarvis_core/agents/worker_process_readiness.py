"""Bounded observation of residual processes in the dedicated worker service."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..timeutil import parse_iso, utcnow

SNAPSHOT = "worker-process-readiness.json"
_SCOPE = "idle_worker_service_cgroup"
_SERVICE = "/jarvisworkers.slice/jarvis-core-worker.service"
_UNKNOWNS = {"active_lane", "unverified_service", "unreadable", "subgroups_present", "ambiguous_membership"}


def _read(path: Path, limit: int) -> str:
    with path.open(encoding="ascii") as stream:
        value = stream.read(limit + 1)
    if len(value) > limit:
        raise ValueError("cgroup evidence exceeds the read bound")
    return value


def idle_process_evidence(
    *,
    pid: int,
    has_inflight: bool,
    membership: Path = Path("/proc/self/cgroup"),
    mount: Path = Path("/sys/fs/cgroup"),
) -> tuple[int | None, str | None]:
    """Report other service members only when no lane is in flight.

    This is not per-task attribution or admission control. An active lane,
    delegated subgroup or invisible membership cannot prove absence.
    """
    if has_inflight:
        return None, "active_lane"
    try:
        if _read(membership, 1024).splitlines() != [f"0::{_SERVICE}"]:
            return None, "unverified_service"
        expected = mount.resolve(strict=True) / _SERVICE.lstrip("/")
        if expected.resolve(strict=True) != expected:
            return None, "unverified_service"
        stats = [_line.split() for _line in _read(expected / "cgroup.stat", 1024).splitlines()]
        descendants = [row[1:] for row in stats if row and row[0] == "nr_descendants"]
        if len(descendants) != 1 or len(descendants[0]) != 1 or not descendants[0][0].isdigit():
            return None, "ambiguous_membership"
        if descendants != [["0"]]:
            return None, "subgroups_present"
        entries = _read(expected / "cgroup.procs", 8192).splitlines()
        if not entries or any(not item.isdigit() or len(item) > 10 or int(item) == 0 for item in entries):
            return None, "ambiguous_membership"
        members = {int(item) for item in entries}
        if pid not in members:
            return None, "ambiguous_membership"
        return len(members) - 1, None
    except (OSError, ValueError, UnicodeError, RuntimeError):
        return None, "unreadable"


def process_view(
    snapshot: dict[str, Any] | None, identity: dict[str, Any] | None, stale_seconds: int
) -> dict[str, Any]:
    unknown = {"status": "unknown", "scope": _SCOPE, "measured_at": None, "other_process_count": None}
    if not snapshot or not identity:
        return unknown
    if snapshot.get("worker_epoch") != identity.get("worker_epoch") or snapshot.get("pid") != identity.get("pid"):
        return unknown
    measured = snapshot.get("measured_at")
    if not isinstance(measured, str):
        return unknown
    try:
        age = (utcnow() - parse_iso(measured)).total_seconds()
    except (TypeError, ValueError, OverflowError):
        return unknown
    if age < -5 or age > stale_seconds:
        return unknown

    count, reason = snapshot.get("other_process_count"), snapshot.get("reason")
    if count is None and isinstance(reason, str) and reason in _UNKNOWNS:
        return {**unknown, "measured_at": measured, "reason": reason}
    if type(count) is not int or not 0 <= count <= 4096 or reason is not None:
        return unknown
    return {**unknown, "status": "observed", "measured_at": measured, "other_process_count": count}
