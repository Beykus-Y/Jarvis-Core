"""Worker-authored evidence for the shared cgroup-v2 budget.

Only the executor worker runs inside the system ``jarvisworkers.slice``. The
control process has its own cgroup and per-run process peaks are not shared
evidence, so control must never substitute either one for this snapshot.

The worker publishes a small document next to its existing identity heartbeat.
Control re-validates every field before exposing it through read-only MCP data;
the worker file is not trusted as an arbitrary JSON blob.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..timeutil import isoformat, parse_iso, utcnow
from .worker_memory import (
    DEFAULT_WORKER_SLICE,
    EXPECTED_WORKER_SLICE_MAX_BYTES,
    MAX_CGROUP_UINT64,
    WorkerMemoryUnavailable,
    WorkerSliceUsage,
    read_worker_slice_usage,
)

WORKER_USAGE_SCHEMA_VERSION = 1
WORKER_USAGE_SOURCE = "worker_cgroup_v2"
WORKER_USAGE_SCOPE = "shared_worker_slice"
WORKER_USAGE_FILENAME = "worker-shared-usage.json"
WORKER_USAGE_MAX_BYTES = 16 * 1024
_FUTURE_TOLERANCE_SECONDS = 5
_SNAPSHOT_REASONS = {"cgroup_unavailable", "capture_error"}


def _configured_cpu_limit(quota_usec: int | None, period_usec: int) -> float | None:
    if quota_usec is None:
        return None
    if (
        type(quota_usec) is not int
        or type(period_usec) is not int
        or quota_usec < 1
        or period_usec < 1
        or quota_usec > MAX_CGROUP_UINT64
        or period_usec > MAX_CGROUP_UINT64
    ):
        return None
    try:
        return round(quota_usec / period_usec, 3)
    except (OverflowError, ZeroDivisionError):
        return None


def _bounded_cgroup_integer(value: Any, *, minimum: int) -> bool:
    return type(value) is int and minimum <= value <= MAX_CGROUP_UINT64


def _worker_usage_is_bounded(usage: WorkerSliceUsage) -> bool:
    cpu = usage.cpu
    memory = usage.memory
    if (
        (cpu.configured_quota_usec is not None and not _bounded_cgroup_integer(cpu.configured_quota_usec, minimum=1))
        or not _bounded_cgroup_integer(cpu.period_usec, minimum=1)
        or not _bounded_cgroup_integer(cpu.observed_usage_usec, minimum=0)
        or any(
            value is not None and not _bounded_cgroup_integer(value, minimum=0)
            for value in (cpu.nr_periods, cpu.nr_throttled, cpu.throttled_usec)
        )
        or not _bounded_cgroup_integer(memory.current_bytes, minimum=0)
        or not _bounded_cgroup_integer(memory.maximum_bytes, minimum=1)
        or memory.maximum_bytes > EXPECTED_WORKER_SLICE_MAX_BYTES
        or memory.current_bytes > memory.maximum_bytes
        or any(
            value is not None and not _bounded_cgroup_integer(value, minimum=0)
            for value in (memory.oom_events, memory.oom_kill_events)
        )
        or (
            memory.events is not None
            and (
                not isinstance(memory.events, dict)
                or any(not _bounded_cgroup_integer(value, minimum=0) for value in memory.events.values())
            )
        )
    ):
        return False
    return True


def snapshot_from_worker_usage(
    usage: WorkerSliceUsage,
    *,
    worker_epoch: str,
    pid: int,
) -> dict[str, Any]:
    """Convert a verified in-worker cgroup read into the published schema."""

    if not _worker_usage_is_bounded(usage):
        return unknown_worker_usage_snapshot(
            worker_epoch=worker_epoch,
            pid=pid,
            measured_at=usage.measured_at,
        )
    cpu = usage.cpu
    memory = usage.memory
    events = dict(memory.events) if memory.events is not None else None
    return {
        "schema_version": WORKER_USAGE_SCHEMA_VERSION,
        "source": WORKER_USAGE_SOURCE,
        "scope": WORKER_USAGE_SCOPE,
        "worker_epoch": worker_epoch,
        "pid": pid,
        "measured_at": usage.measured_at,
        "status": "observed",
        "cpu": {
            "configured_limit": _configured_cpu_limit(cpu.configured_quota_usec, cpu.period_usec),
            "configured_quota_usec": cpu.configured_quota_usec,
            "period_usec": cpu.period_usec,
            "observed_usage_usec": cpu.observed_usage_usec,
            "nr_periods": cpu.nr_periods,
            "nr_throttled": cpu.nr_throttled,
            "throttled_usec": cpu.throttled_usec,
        },
        "memory": {
            "configured_limit_bytes": memory.maximum_bytes,
            "observed_bytes": memory.current_bytes,
            "oom_events": memory.oom_events,
            "oom_kill_events": memory.oom_kill_events,
            "events": events,
        },
    }


def unknown_worker_usage_snapshot(
    *,
    worker_epoch: str,
    pid: int,
    measured_at: str | None = None,
    reason: str = "cgroup_unavailable",
) -> dict[str, Any]:
    """A worker-authored explicit unknown, never fabricated zero usage."""

    return {
        "schema_version": WORKER_USAGE_SCHEMA_VERSION,
        "source": WORKER_USAGE_SOURCE,
        "scope": WORKER_USAGE_SCOPE,
        "worker_epoch": worker_epoch,
        "pid": pid,
        "measured_at": measured_at or isoformat(utcnow()),
        "status": "unknown",
        "reason": reason if reason in _SNAPSHOT_REASONS else "cgroup_unavailable",
        "cpu": None,
        "memory": None,
    }


def capture_worker_usage_snapshot(
    *,
    worker_epoch: str,
    pid: int,
    proc_cgroup: Path = Path("/proc/self/cgroup"),
    cgroup_mount: Path = Path("/sys/fs/cgroup"),
    worker_slice: str = DEFAULT_WORKER_SLICE,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Best-effort snapshot from inside the shared worker slice."""

    measured_at = isoformat(now or utcnow())
    try:
        usage = read_worker_slice_usage(
            proc_cgroup=proc_cgroup,
            cgroup_mount=cgroup_mount,
            worker_slice=worker_slice,
            now=now,
        )
    except WorkerMemoryUnavailable:
        return unknown_worker_usage_snapshot(
            worker_epoch=worker_epoch,
            pid=pid,
            measured_at=measured_at,
        )
    return snapshot_from_worker_usage(usage, worker_epoch=worker_epoch, pid=pid)


def unknown_worker_shared_usage(
    *,
    evidence: str = "missing",
    measured_at: str | None = None,
    age_seconds: float | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "status": "unknown",
        "evidence": evidence,
        "source": WORKER_USAGE_SOURCE,
        "scope": WORKER_USAGE_SCOPE,
        "measured_at": measured_at,
        "age_seconds": age_seconds,
        "freshness": "unknown",
        "cpu": None,
        "memory": None,
    }
    if reason in _SNAPSHOT_REASONS:
        result["reason"] = reason
    return result


def _optional_int(value: Any, *, minimum: int) -> int | None:
    if value is None:
        return None
    if type(value) is not int or value < minimum or value > MAX_CGROUP_UINT64:
        raise ValueError("invalid integer")
    return value


def _required_int(value: Any, *, minimum: int) -> int:
    parsed = _optional_int(value, minimum=minimum)
    if parsed is None:
        raise ValueError("missing integer")
    return parsed


def _counter_name(value: Any) -> str:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 64
        or not all(
            character.isascii() and (character.islower() or character.isdigit() or character == "_")
            for character in value
        )
    ):
        raise ValueError("invalid counter name")
    return value


def _normalize_cpu(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    try:
        quota = _optional_int(value.get("configured_quota_usec"), minimum=1)
        period = _required_int(value.get("period_usec"), minimum=1)
        usage = _required_int(value.get("observed_usage_usec"), minimum=0)
        nr_periods = _optional_int(value.get("nr_periods"), minimum=0)
        nr_throttled = _optional_int(value.get("nr_throttled"), minimum=0)
        throttled_usec = _optional_int(value.get("throttled_usec"), minimum=0)
    except (ValueError, OverflowError):
        return None
    configured_limit = _configured_cpu_limit(quota, period)
    if quota is not None and configured_limit is None:
        return None
    return {
        "configured_limit": configured_limit,
        "configured_quota_usec": quota,
        "period_usec": period,
        "observed_usage_usec": usage,
        "nr_periods": nr_periods,
        "nr_throttled": nr_throttled,
        "throttled_usec": throttled_usec,
    }


def _normalize_memory(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    try:
        maximum = _required_int(value.get("configured_limit_bytes"), minimum=1)
        current = _required_int(value.get("observed_bytes"), minimum=0)
        if maximum > EXPECTED_WORKER_SLICE_MAX_BYTES or current > maximum:
            return None
        events_value = value.get("events")
        events: dict[str, int] | None = None
        if events_value is not None:
            if not isinstance(events_value, dict):
                return None
            events = {}
            for key, counter in events_value.items():
                events[_counter_name(key)] = _required_int(counter, minimum=0)
        oom_events = _optional_int(value.get("oom_events"), minimum=0)
        oom_kill_events = _optional_int(value.get("oom_kill_events"), minimum=0)
    except ValueError:
        return None
    if events is not None:
        if oom_events is not None and events.get("oom") not in {None, oom_events}:
            return None
        if oom_kill_events is not None and events.get("oom_kill") not in {None, oom_kill_events}:
            return None
        if oom_events is None:
            oom_events = events.get("oom")
        if oom_kill_events is None:
            oom_kill_events = events.get("oom_kill")
    return {
        "configured_limit_bytes": maximum,
        "observed_bytes": current,
        "oom_events": oom_events,
        "oom_kill_events": oom_kill_events,
        "events": events,
    }


def _normalized_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = parse_iso(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(timezone.utc)


def normalize_worker_shared_usage(
    value: Any,
    *,
    worker_epoch: str | None,
    worker_pid: int | None,
    stale_after_seconds: int,
    now: datetime | None = None,
    worker_running: bool = True,
    force_stale: bool = False,
) -> dict[str, Any]:
    """Re-validate a worker snapshot before publishing it through MCP.

    Only the normalized contract is copied. A malformed, mismatched, stale, or
    future document is never presented as a fresh shared measurement.
    """

    if not isinstance(value, dict):
        return unknown_worker_shared_usage(evidence="missing")
    if (
        type(value.get("schema_version")) is not int
        or value.get("schema_version") != WORKER_USAGE_SCHEMA_VERSION
        or value.get("source") != WORKER_USAGE_SOURCE
        or value.get("scope") != WORKER_USAGE_SCOPE
    ):
        return unknown_worker_shared_usage(evidence="invalid_worker_snapshot")
    epoch = value.get("worker_epoch")
    if not isinstance(worker_epoch, str) or not worker_epoch or epoch != worker_epoch:
        return unknown_worker_shared_usage(evidence="worker_epoch_mismatch")
    pid = value.get("pid")
    if type(pid) is not int or pid <= 0 or worker_pid is None or pid != worker_pid:
        return unknown_worker_shared_usage(evidence="worker_pid_mismatch")

    measured = _normalized_timestamp(value.get("measured_at"))
    if measured is None:
        return unknown_worker_shared_usage(evidence="invalid_timestamp")
    current_time = now or utcnow()
    age = (current_time - measured).total_seconds()
    measured_at = isoformat(measured)
    age_seconds = round(age, 3)
    if age < -_FUTURE_TOLERANCE_SECONDS:
        return unknown_worker_shared_usage(
            evidence="future_timestamp",
            measured_at=measured_at,
            age_seconds=age_seconds,
        )

    reason_value = value.get("reason")
    reason = reason_value if isinstance(reason_value, str) and reason_value in _SNAPSHOT_REASONS else None
    if value.get("status") != "observed":
        return unknown_worker_shared_usage(
            evidence="worker_cgroup_unavailable",
            measured_at=measured_at,
            age_seconds=age_seconds,
            reason=reason,
        )

    cpu = _normalize_cpu(value.get("cpu"))
    memory = _normalize_memory(value.get("memory"))
    if cpu is None or memory is None:
        return unknown_worker_shared_usage(
            evidence="invalid_worker_snapshot",
            measured_at=measured_at,
            age_seconds=age_seconds,
        )

    threshold = stale_after_seconds if isinstance(stale_after_seconds, int) else 0
    if not worker_running:
        status = "stale"
        evidence = "worker_not_running"
        freshness = "stale"
    elif force_stale or age > max(0, threshold):
        status = "stale"
        evidence = "worker_reported_stale"
        freshness = "stale"
    else:
        status = "observed"
        evidence = WORKER_USAGE_SOURCE
        freshness = "fresh"
    return {
        "status": status,
        "evidence": evidence,
        "source": WORKER_USAGE_SOURCE,
        "scope": WORKER_USAGE_SCOPE,
        "measured_at": measured_at,
        "age_seconds": age_seconds,
        "freshness": freshness,
        "cpu": cpu,
        "memory": memory,
    }
