"""Fail-closed observations and admission math for the shared worker cgroup.

This module only reads cgroup-v2 state. Callers must serialize the read/decision/
reservation sequence and repeat it immediately before starting each pending lane;
the snapshot by itself is not an atomic reservation or a memory guarantee.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath

from ..timeutil import isoformat, utcnow

DEFAULT_WORKER_SLICE = "/jarvisworkers.slice"
EXPECTED_WORKER_SLICE_MAX_BYTES = 2 * 1024 * 1024 * 1024
MAX_WORKER_LANES = 3
MAX_CGROUP_UINT64 = (1 << 64) - 1


class WorkerMemoryUnavailable(RuntimeError):
    """Raised when the shared worker slice cannot be verified safely."""


@dataclass(frozen=True)
class WorkerSliceMemory:
    current_bytes: int
    maximum_bytes: int
    oom_events: int | None = None
    oom_kill_events: int | None = None
    events: dict[str, int] | None = None


@dataclass(frozen=True)
class WorkerSliceCpu:
    configured_quota_usec: int | None
    period_usec: int
    observed_usage_usec: int
    nr_periods: int | None = None
    nr_throttled: int | None = None
    throttled_usec: int | None = None


@dataclass(frozen=True)
class WorkerSliceUsage:
    measured_at: str
    cpu: WorkerSliceCpu
    memory: WorkerSliceMemory


@dataclass(frozen=True)
class LaneAdmission:
    allowed: bool
    reason: str
    projected_bytes: int | None
    remaining_bytes: int | None


def memory_gate_required(max_concurrency: int) -> bool:
    """Keep the legacy one-lane path ungated; require evidence for extra lanes."""

    if (
        not _valid_integer(max_concurrency, minimum=1)
        or max_concurrency > MAX_WORKER_LANES
    ):
        raise ValueError("worker concurrency must be between 1 and 3")
    return max_concurrency > 1


def _worker_slice_root(
    *,
    proc_cgroup: Path,
    cgroup_mount: Path,
    worker_slice: str,
) -> Path:
    """Resolve the exact shared system slice after verifying process membership."""

    expected = _validated_slice(worker_slice)
    try:
        membership_text = proc_cgroup.read_text(encoding="ascii")
    except (OSError, UnicodeError) as exc:
        raise WorkerMemoryUnavailable("cannot read process cgroup membership") from exc
    membership = _unified_membership(membership_text)
    if membership != expected and not membership.startswith(expected + "/"):
        raise WorkerMemoryUnavailable("process is outside the configured worker slice")

    try:
        mount = cgroup_mount.resolve(strict=True)
        root = (mount / expected.lstrip("/")).resolve(strict=True)
        member = (mount / membership.lstrip("/")).resolve(strict=True)
    except OSError as exc:
        raise WorkerMemoryUnavailable("worker cgroup path is unavailable") from exc
    if root != mount / expected.lstrip("/") or not root.is_dir():
        raise WorkerMemoryUnavailable("worker slice root is not the exact cgroup directory")
    if (
        member != mount / membership.lstrip("/")
        or not member.is_dir()
        or not member.is_relative_to(root)
    ):
        raise WorkerMemoryUnavailable("process cgroup is not a verified worker-slice descendant")
    return root


def _read_slice_memory(root: Path) -> WorkerSliceMemory:
    current = _read_integer(root / "memory.current", minimum=0)
    maximum = _read_integer(root / "memory.max", minimum=1)
    if maximum > EXPECTED_WORKER_SLICE_MAX_BYTES:
        raise WorkerMemoryUnavailable("worker slice memory limit exceeds the approved 2 GiB budget")
    if current > maximum:
        raise WorkerMemoryUnavailable("worker slice usage exceeds its configured memory limit")
    events = _read_optional_events(root / "memory.events")
    return WorkerSliceMemory(
        current_bytes=current,
        maximum_bytes=maximum,
        oom_events=events.get("oom") if events is not None else None,
        oom_kill_events=events.get("oom_kill") if events is not None else None,
        events=events,
    )


def _read_slice_cpu(root: Path) -> WorkerSliceCpu:
    try:
        quota_text = (root / "cpu.max").read_text(encoding="ascii").strip()
    except (OSError, UnicodeError) as exc:
        raise WorkerMemoryUnavailable("required cgroup CPU quota evidence is unavailable") from exc
    parts = quota_text.split()
    if len(parts) != 2:
        raise WorkerMemoryUnavailable("cgroup CPU quota evidence is malformed")
    quota_raw, period_raw = parts
    period = _parse_integer(period_raw, minimum=1, message="cgroup CPU period is invalid")
    quota = (
        None
        if quota_raw == "max"
        else _parse_integer(
            quota_raw,
            minimum=1,
            message="cgroup CPU quota is invalid",
        )
    )
    stat = _read_event_counters(root / "cpu.stat", required={"usage_usec"})
    return WorkerSliceCpu(
        configured_quota_usec=quota,
        period_usec=period,
        observed_usage_usec=stat["usage_usec"],
        nr_periods=stat.get("nr_periods"),
        nr_throttled=stat.get("nr_throttled"),
        throttled_usec=stat.get("throttled_usec"),
    )


def read_worker_slice_memory(
    *,
    proc_cgroup: Path = Path("/proc/self/cgroup"),
    cgroup_mount: Path = Path("/sys/fs/cgroup"),
    worker_slice: str = DEFAULT_WORKER_SLICE,
) -> WorkerSliceMemory:
    """Read the exact shared system slice after verifying this process belongs to it.

    The process may be in the slice root or any descendant. Measurements always
    come from the slice root so they cover the shared budget, not a leaf service.
    Missing, malformed, unlimited, escaped, or already-over-limit evidence fails
    closed by raising :class:`WorkerMemoryUnavailable`.
    """

    root = _worker_slice_root(
        proc_cgroup=proc_cgroup,
        cgroup_mount=cgroup_mount,
        worker_slice=worker_slice,
    )
    return _read_slice_memory(root)


def read_worker_slice_usage(
    *,
    proc_cgroup: Path = Path("/proc/self/cgroup"),
    cgroup_mount: Path = Path("/sys/fs/cgroup"),
    worker_slice: str = DEFAULT_WORKER_SLICE,
    now: datetime | None = None,
) -> WorkerSliceUsage:
    """Read configured/current CPU and memory evidence from the shared slice root."""

    root = _worker_slice_root(
        proc_cgroup=proc_cgroup,
        cgroup_mount=cgroup_mount,
        worker_slice=worker_slice,
    )
    memory = _read_slice_memory(root)
    return WorkerSliceUsage(
        measured_at=isoformat(now or utcnow()),
        cpu=_read_slice_cpu(root),
        memory=memory,
    )


def decide_additional_lanes(
    memory: WorkerSliceMemory | None,
    *,
    reserved_bytes: int,
    reservation_per_lane_bytes: int,
    additional_lanes: int = 1,
    pressure_threshold_bytes: int | None = None,
) -> LaneAdmission:
    """Return whether more lanes fit under explicit memory reservations.

    ``reserved_bytes`` represents projected growth already promised to active or
    queued lanes but not yet reflected in ``memory.current``. Callers must avoid
    double-counting measured memory and must hold a lock or equivalent around
    this decision and reservation update. No reservation size or threshold is
    guessed by this helper.
    """

    if memory is None:
        return LaneAdmission(False, "memory_unknown", None, None)
    if (
        not _valid_integer(reserved_bytes, minimum=0)
        or not _valid_integer(reservation_per_lane_bytes, minimum=1)
        or not _valid_integer(additional_lanes, minimum=1)
        or memory.maximum_bytes <= 0
        or memory.current_bytes < 0
        or memory.current_bytes > memory.maximum_bytes
    ):
        return LaneAdmission(False, "invalid_memory_evidence", None, None)
    if pressure_threshold_bytes is not None and (
        not _valid_integer(pressure_threshold_bytes, minimum=1)
        or pressure_threshold_bytes > memory.maximum_bytes
    ):
        return LaneAdmission(False, "invalid_pressure_threshold", None, None)

    projected = (
        memory.current_bytes + reserved_bytes + reservation_per_lane_bytes * additional_lanes
    )
    remaining = max(0, memory.maximum_bytes - memory.current_bytes - reserved_bytes)
    if pressure_threshold_bytes is not None and projected > pressure_threshold_bytes:
        return LaneAdmission(False, "pressure_threshold", projected, remaining)
    if projected > memory.maximum_bytes:
        return LaneAdmission(False, "memory_limit", projected, remaining)
    return LaneAdmission(True, "within_budget", projected, remaining)


def memory_event_deltas(
    before: WorkerSliceMemory,
    after: WorkerSliceMemory,
) -> dict[str, int] | None:
    """Return monotonic OOM counter deltas, or unknown if either sample is absent/reset."""

    if before.oom_events is None or after.oom_events is None:
        return None
    if before.oom_kill_events is None or after.oom_kill_events is None:
        return None
    if (
        after.oom_events < before.oom_events
        or after.oom_kill_events < before.oom_kill_events
    ):
        return None
    return {
        "oom": after.oom_events - before.oom_events,
        "oom_kill": after.oom_kill_events - before.oom_kill_events,
    }


def _validated_slice(value: str) -> str:
    path = PurePosixPath(value)
    if not path.is_absolute() or len(path.parts) != 2 or path.parts[1] != "jarvisworkers.slice":
        raise WorkerMemoryUnavailable("worker slice name is not the exact approved system slice")
    return str(path)


def _unified_membership(contents: str) -> str:
    entries = [line[3:] for line in contents.splitlines() if line.startswith("0::")]
    if len(entries) != 1:
        raise WorkerMemoryUnavailable("unified cgroup-v2 membership is missing or ambiguous")
    value = entries[0]
    path = PurePosixPath(value)
    if (
        not path.is_absolute()
        or str(path) != value
        or any(part in {".", ".."} for part in path.parts)
        or "//" in value
    ):
        raise WorkerMemoryUnavailable("process cgroup membership is malformed")
    return value


def _parse_integer(raw: str, *, minimum: int, message: str) -> int:
    if not raw or len(raw) > 20 or not raw.isascii() or not raw.isdecimal():
        raise WorkerMemoryUnavailable(message)
    value = int(raw)
    if value < minimum or value > MAX_CGROUP_UINT64:
        raise WorkerMemoryUnavailable(message)
    return value


def _read_integer(path: Path, *, minimum: int) -> int:
    try:
        raw = path.read_text(encoding="ascii").strip()
    except (OSError, UnicodeError) as exc:
        raise WorkerMemoryUnavailable("required cgroup memory evidence is unavailable") from exc
    return _parse_integer(
        raw,
        minimum=minimum,
        message="cgroup memory evidence is not a finite integer",
    )


def _read_event_counters(
    path: Path,
    *,
    required: set[str] | None = None,
    missing_ok: bool = False,
) -> dict[str, int] | None:
    try:
        raw = path.read_text(encoding="ascii")
    except FileNotFoundError as exc:
        if missing_ok:
            return None
        raise WorkerMemoryUnavailable("required cgroup counters are unavailable") from exc
    except (OSError, UnicodeError) as exc:
        raise WorkerMemoryUnavailable("cgroup event counters are unreadable") from exc
    result: dict[str, int] = {}
    for line in raw.splitlines():
        parts = line.split()
        if len(parts) != 2 or parts[0] in result:
            raise WorkerMemoryUnavailable("cgroup event counters are malformed")
        result[parts[0]] = _parse_integer(
            parts[1],
            minimum=0,
            message="cgroup event counters are malformed",
        )
    if required is not None and not required.issubset(result):
        raise WorkerMemoryUnavailable("required cgroup counters are missing")
    return result


def _read_optional_events(path: Path) -> dict[str, int] | None:
    return _read_event_counters(path, missing_ok=True)

def _valid_integer(value: object, *, minimum: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= minimum
