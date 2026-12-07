"""Fail-closed lifecycle proof for the exclusive Antigravity pool pilot."""

from __future__ import annotations

import os
from pathlib import Path

from .worker_process_readiness import idle_process_evidence

PROOF = "exclusive_worker_cgroup_v1"
_CGROUP_MOUNT = Path("/sys/fs/cgroup")


def _read(path: Path, limit: int) -> str:
    with path.open(encoding="ascii") as stream:
        result = stream.read(limit + 1)
    if len(result) > limit:
        raise ValueError("unbounded process metadata")
    return result


def exclusive_cgroup_empty() -> bool:
    """Only our worker PID is present in the protected, exact system service."""
    try:
        # ProtectControlGroups=true exposes the unified hierarchy read-only.
        # Reject writable aliases as well as a writable canonical mount.
        if not os.statvfs(_CGROUP_MOUNT).f_flag & os.ST_RDONLY:
            return False
        mounts = [line.split(" - ", 1) for line in _read(Path("/proc/self/mountinfo"), 256 * 1024).splitlines()]
        cgroups = []
        for left, right in mounts:
            root, target, options = left.split()[3:6]
            filesystem = right.split()[0]
            if filesystem not in ("cgroup", "cgroup2"):
                continue
            if "ro" not in options.split(","):
                return False
            cgroups.append((root, target, filesystem))
        if ("/", str(_CGROUP_MOUNT), "cgroup2") not in cgroups:
            return False

        status = dict(
            (key, value.strip())
            for key, value in (line.split(":", 1) for line in _read(Path("/proc/self/status"), 32 * 1024).splitlines())
        )
        if status.get("NoNewPrivs") != "1" or any(
            int(status.get(key, "-1"), 16) != 0 for key in ("CapEff", "CapPrm", "CapBnd")
        ):
            return False
        count, reason = idle_process_evidence(pid=os.getpid(), has_inflight=False)
        return count == 0 and reason is None
    except (OSError, ValueError, UnicodeError, IndexError):
        return False
