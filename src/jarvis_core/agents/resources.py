"""Best-effort resource accounting and CPU affinity for executor process trees."""

from __future__ import annotations

import os
import signal
import time
from dataclasses import dataclass, field

_PAGE_SIZE = os.sysconf("SC_PAGE_SIZE")
_CLK_TCK = os.sysconf("SC_CLK_TCK")


@dataclass(frozen=True)
class ProcessSample:
    pid_count: int
    rss_bytes: int
    cpu_seconds: float


def _stat_fields(pid: int) -> list[str] | None:
    try:
        with open(f"/proc/{pid}/stat", encoding="ascii") as handle:
            raw = handle.read()
    except (OSError, ValueError):
        return None
    end = raw.rfind(")")
    if end < 0:
        return None
    return raw[end + 2 :].split()


def _parent_pid(pid: int) -> int | None:
    fields = _stat_fields(pid)
    if not fields:
        return None
    try:
        return int(fields[1])
    except (IndexError, ValueError):
        return None


def process_tree(root_pid: int) -> list[int]:
    if root_pid <= 0:
        return []
    children: dict[int, list[int]] = {}
    try:
        entries = os.listdir("/proc")
    except OSError:
        return [root_pid]
    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        parent = _parent_pid(pid)
        if parent is not None:
            children.setdefault(parent, []).append(pid)
    result: list[int] = []
    queue = [root_pid]
    while queue:
        pid = queue.pop()
        result.append(pid)
        queue.extend(children.get(pid, ()))
    return result


def sample_process_tree(root_pid: int) -> ProcessSample:
    rss = 0
    cpu_ticks = 0
    pids = process_tree(root_pid)
    for pid in pids:
        fields = _stat_fields(pid)
        if not fields:
            continue
        try:
            cpu_ticks += int(fields[11]) + int(fields[12])
            rss += int(fields[21]) * _PAGE_SIZE
        except (IndexError, ValueError):
            continue
    return ProcessSample(pid_count=len(pids), rss_bytes=rss, cpu_seconds=cpu_ticks / _CLK_TCK)


@dataclass
class ProcessTracker:
    root_pid: int
    started_monotonic: float = field(default_factory=time.monotonic)
    peak_rss_bytes: int = 0
    peak_cpu_percent: float | None = None
    cpu_seconds_total: float | None = None
    _last: ProcessSample | None = None
    _last_at: float | None = None

    def observe(self) -> ProcessSample:
        now = time.monotonic()
        sample = sample_process_tree(self.root_pid)
        if sample.pid_count == 0:
            return sample
        self.peak_rss_bytes = max(self.peak_rss_bytes, sample.rss_bytes)
        if self._last is not None and self._last_at is not None:
            elapsed = max(0.001, now - self._last_at)
            delta_cpu = max(0.0, sample.cpu_seconds - self._last.cpu_seconds)
            percent = delta_cpu / elapsed * 100.0
            self.peak_cpu_percent = max(self.peak_cpu_percent or 0.0, percent)
        self._last = sample
        self._last_at = now
        self.cpu_seconds_total = sample.cpu_seconds
        return sample

    def metrics(self, *, active_seconds: float) -> dict[str, float | int | None]:
        return {
            "cpu_peak_percent": round(self.peak_cpu_percent, 3) if self.peak_cpu_percent is not None else None,
            "cpu_seconds_total": round(self.cpu_seconds_total, 3) if self.cpu_seconds_total is not None else None,
            "ram_peak_bytes": self.peak_rss_bytes or None,
            "active_seconds": round(active_seconds, 3),
        }


class ResourceGovernor:
    """Soft governor for hosts without a delegated cgroup.

    Production must additionally place the supervisor unit in a 2 CPU / 2 GiB
    cgroup (see deploy/systemd). This class pins the child tree to two CPUs,
    samples RSS, and lets the supervisor kill the process group on overshoot.
    """

    def __init__(self, *, cpu_limit: int, memory_limit_mb: int) -> None:
        self.cpu_limit = cpu_limit
        self.memory_limit_bytes = memory_limit_mb * 1024 * 1024
        try:
            available = sorted(os.sched_getaffinity(0))
        except OSError:
            available = list(range(os.cpu_count() or 1))
        self.cpus = set(available[: max(1, cpu_limit)])

    def apply_affinity(self, pid: int) -> None:
        try:
            os.sched_setaffinity(pid, self.cpus)
        except OSError:
            return

    def memory_exceeded(self, sample: ProcessSample) -> bool:
        return sample.rss_bytes > self.memory_limit_bytes

    def terminate_group(self, pgid: int, sig: int = signal.SIGTERM) -> None:
        try:
            os.killpg(pgid, sig)
        except ProcessLookupError:
            return
        except OSError:
            return
