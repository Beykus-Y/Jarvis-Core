"""Read-only runtime evidence for agent preflight."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from ..timeutil import utcnow


def _read_int(path: Path) -> int | None:
    try:
        value = path.read_text(encoding="ascii").strip()
        return int(value) if value != "max" else None
    except (OSError, ValueError):
        return None


def _read_cpu_usage(path: Path) -> int | None:
    try:
        for line in path.read_text(encoding="ascii").splitlines():
            key, value = line.split()
            if key == "usage_usec":
                return int(value)
    except (OSError, ValueError):
        return None
    return None


def resource_evidence(root: Path | None) -> dict[str, Any]:
    """Measure only the caller's cgroup and an explicitly supplied project's filesystem."""
    measured_at = utcnow().isoformat().replace("+00:00", "Z")
    result: dict[str, Any] = {
        "measured_at": measured_at,
        "cgroup_scope": "control_process_cgroup",
        "cpu": {"configured_limit": None, "observed_usage_usec": None, "source": None},
        "memory": {"configured_limit_bytes": None, "observed_bytes": None, "source": None},
        "disk": {"used_bytes": None, "available_bytes": None, "source": None, "scope": "project_filesystem"},
    }
    if root is not None:
        try:
            statvfs = os.statvfs(root)
            result["disk"].update(
                {
                    "used_bytes": (statvfs.f_blocks - statvfs.f_bfree) * statvfs.f_frsize,
                    "available_bytes": statvfs.f_bavail * statvfs.f_frsize,
                    "source": "statvfs",
                }
            )
        except OSError:
            pass
    try:
        lines = Path("/proc/self/cgroup").read_text(encoding="ascii").splitlines()
        rel = next(line.split("::", 1)[1] for line in lines if line.startswith("0::"))
        base = (Path("/sys/fs/cgroup") / rel.lstrip("/")).resolve()
        if base.is_dir() and base.is_relative_to(Path("/sys/fs/cgroup")):
            quota = (base / "cpu.max").read_text().split()
            if len(quota) == 2 and quota[0] != "max":
                result["cpu"]["configured_limit"] = round(int(quota[0]) / int(quota[1]), 3)
            result["cpu"]["observed_usage_usec"] = _read_cpu_usage(base / "cpu.stat")
            result["cpu"]["source"] = "cgroup-v2"
            result["memory"]["configured_limit_bytes"] = _read_int(base / "memory.max")
            result["memory"]["observed_bytes"] = _read_int(base / "memory.current")
            result["memory"]["source"] = "cgroup-v2"
    except (OSError, StopIteration, ValueError, IndexError):
        pass
    return result


def freshness(checked_at: str | None, stale_after_seconds: int) -> dict[str, Any]:
    if not checked_at:
        return {"status": "unknown", "checked_at": None, "age_seconds": None}
    try:
        from datetime import datetime

        checked = datetime.fromisoformat(checked_at.replace("Z", "+00:00"))
        age = max(0.0, (utcnow() - checked).total_seconds())
    except (ValueError, TypeError):
        return {"status": "unknown", "checked_at": checked_at, "age_seconds": None}
    return {
        "status": "stale" if age > stale_after_seconds else "fresh",
        "checked_at": checked_at,
        "age_seconds": round(age, 3),
    }
