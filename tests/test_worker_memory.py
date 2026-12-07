from __future__ import annotations

from pathlib import Path

import pytest

from jarvis_core.agents.worker_memory import (
    LaneAdmission,
    WorkerMemoryUnavailable,
    WorkerSliceMemory,
    decide_additional_lanes,
    memory_event_deltas,
    memory_gate_required,
    read_worker_slice_memory,
)


def _cgroup_fixture(tmp_path: Path, membership: str = "/jarvisworkers.slice/jarvis-core-worker.service"):
    mount = tmp_path / "sys" / "fs" / "cgroup"
    slice_root = mount / "jarvisworkers.slice"
    slice_root.mkdir(parents=True, exist_ok=True)
    member = mount / membership.lstrip("/")
    member.mkdir(parents=True, exist_ok=True)
    (slice_root / "memory.current").write_text("343932928\n", encoding="ascii")
    (slice_root / "memory.max").write_text("2147483648\n", encoding="ascii")
    (slice_root / "memory.events").write_text("low 0\nhigh 0\nmax 0\noom 2\noom_kill 1\n", encoding="ascii")
    proc_cgroup = tmp_path / "proc" / "self" / "cgroup"
    proc_cgroup.parent.mkdir(parents=True)
    proc_cgroup.write_text(f"0::{membership}\n", encoding="ascii")
    return proc_cgroup, mount, slice_root


def test_reads_shared_slice_root_for_verified_descendant(tmp_path):
    proc_cgroup, mount, _ = _cgroup_fixture(tmp_path)

    result = read_worker_slice_memory(proc_cgroup=proc_cgroup, cgroup_mount=mount)

    assert result == WorkerSliceMemory(
        current_bytes=343932928,
        maximum_bytes=2147483648,
        oom_events=2,
        oom_kill_events=1,
        events={"low": 0, "high": 0, "max": 0, "oom": 2, "oom_kill": 1},
    )


def test_reads_when_process_is_directly_in_exact_slice_root(tmp_path):
    proc_cgroup, mount, _ = _cgroup_fixture(tmp_path, "/jarvisworkers.slice")

    result = read_worker_slice_memory(proc_cgroup=proc_cgroup, cgroup_mount=mount)

    assert result.current_bytes == 343932928


@pytest.mark.parametrize(
    "membership",
    [
        "/system.slice/jarvis-core-worker.service",
        "/jarvisworkers.slice-evil/worker.service",
        "/jarvisworkers.slice/../system.slice/worker.service",
        "/jarvisworkers.slice//worker.service",
    ],
)
def test_rejects_wrong_or_malformed_membership(tmp_path, membership):
    proc_cgroup, mount, _ = _cgroup_fixture(tmp_path, membership)

    with pytest.raises(WorkerMemoryUnavailable):
        read_worker_slice_memory(proc_cgroup=proc_cgroup, cgroup_mount=mount)


def test_rejects_ambiguous_or_missing_unified_membership(tmp_path):
    proc_cgroup, mount, _ = _cgroup_fixture(tmp_path)
    proc_cgroup.write_text(
        "0::/jarvisworkers.slice/worker.service\n0::/jarvisworkers.slice/other.service\n", encoding="ascii"
    )

    with pytest.raises(WorkerMemoryUnavailable):
        read_worker_slice_memory(proc_cgroup=proc_cgroup, cgroup_mount=mount)

    proc_cgroup.write_text("1:cpu:/jarvisworkers.slice/worker.service\n", encoding="ascii")
    with pytest.raises(WorkerMemoryUnavailable):
        read_worker_slice_memory(proc_cgroup=proc_cgroup, cgroup_mount=mount)


@pytest.mark.parametrize(
    ("filename", "contents"),
    [
        ("memory.current", ""),
        ("memory.current", "NaN"),
        ("memory.current", "-1"),
        ("memory.max", "max"),
    ],
)
def test_rejects_missing_nonfinite_or_unbounded_memory_values(tmp_path, filename, contents):
    proc_cgroup, mount, root = _cgroup_fixture(tmp_path)
    (root / filename).write_text(contents, encoding="ascii")

    with pytest.raises(WorkerMemoryUnavailable):
        read_worker_slice_memory(proc_cgroup=proc_cgroup, cgroup_mount=mount)


def test_rejects_over_limit_usage_and_unavailable_slice_file(tmp_path):
    proc_cgroup, mount, root = _cgroup_fixture(tmp_path)
    (root / "memory.current").write_text("2147483649\n", encoding="ascii")
    with pytest.raises(WorkerMemoryUnavailable, match="exceeds"):
        read_worker_slice_memory(proc_cgroup=proc_cgroup, cgroup_mount=mount)

    (root / "memory.current").unlink()
    with pytest.raises(WorkerMemoryUnavailable):
        read_worker_slice_memory(proc_cgroup=proc_cgroup, cgroup_mount=mount)


def test_rejects_slice_configured_above_approved_shared_budget(tmp_path):
    proc_cgroup, mount, root = _cgroup_fixture(tmp_path)
    (root / "memory.max").write_text("2147483649\n", encoding="ascii")

    with pytest.raises(WorkerMemoryUnavailable, match="exceeds the approved"):
        read_worker_slice_memory(proc_cgroup=proc_cgroup, cgroup_mount=mount)


def test_rejects_symlinked_slice_or_member_paths(tmp_path):
    proc_cgroup, mount, root = _cgroup_fixture(tmp_path)
    member = mount / "jarvisworkers.slice" / "jarvis-core-worker.service"
    member.rename(member.with_name("real-worker.service"))
    member.symlink_to(member.with_name("real-worker.service"), target_is_directory=True)

    with pytest.raises(WorkerMemoryUnavailable, match="descendant"):
        read_worker_slice_memory(proc_cgroup=proc_cgroup, cgroup_mount=mount)

    member.unlink()
    root.rename(mount / "real-slice")
    (mount / "real-slice" / "jarvis-core-worker.service").mkdir()
    (mount / "jarvisworkers.slice").symlink_to(mount / "real-slice", target_is_directory=True)
    with pytest.raises(WorkerMemoryUnavailable):
        read_worker_slice_memory(proc_cgroup=proc_cgroup, cgroup_mount=mount)


def test_admission_uses_current_plus_reservations_and_explicit_pressure_limit():
    memory = WorkerSliceMemory(current_bytes=300, maximum_bytes=1000)

    admitted = decide_additional_lanes(
        memory,
        reserved_bytes=100,
        reservation_per_lane_bytes=200,
        additional_lanes=3,
        pressure_threshold_bytes=1000,
    )
    assert admitted == LaneAdmission(True, "within_budget", 1000, 600)

    denied_by_pressure = decide_additional_lanes(
        memory,
        reserved_bytes=100,
        reservation_per_lane_bytes=200,
        additional_lanes=3,
        pressure_threshold_bytes=900,
    )
    assert denied_by_pressure == LaneAdmission(False, "pressure_threshold", 1000, 600)

    denied_by_limit = decide_additional_lanes(
        memory, reserved_bytes=100, reservation_per_lane_bytes=201, additional_lanes=3
    )
    assert denied_by_limit == LaneAdmission(False, "memory_limit", 1003, 600)


def test_memory_gate_preserves_single_lane_default():
    assert memory_gate_required(1) is False
    assert memory_gate_required(2) is True
    assert memory_gate_required(3) is True
    with pytest.raises(ValueError):
        memory_gate_required(0)
    with pytest.raises(ValueError):
        memory_gate_required(4)


def test_admission_fails_closed_for_unknown_or_invalid_evidence():
    assert decide_additional_lanes(None, reserved_bytes=0, reservation_per_lane_bytes=1) == LaneAdmission(
        False, "memory_unknown", None, None
    )
    assert (
        decide_additional_lanes(
            WorkerSliceMemory(current_bytes=1200, maximum_bytes=1000),
            reserved_bytes=0,
            reservation_per_lane_bytes=1,
        ).allowed
        is False
    )
    assert (
        decide_additional_lanes(
            WorkerSliceMemory(current_bytes=1, maximum_bytes=1000),
            reserved_bytes=True,
            reservation_per_lane_bytes=1,
        ).reason
        == "invalid_memory_evidence"
    )
    assert (
        decide_additional_lanes(
            WorkerSliceMemory(current_bytes=1, maximum_bytes=1000),
            reserved_bytes=0,
            reservation_per_lane_bytes=1,
            pressure_threshold_bytes=1001,
        ).reason
        == "invalid_pressure_threshold"
    )


def test_oom_event_deltas_are_reported_only_for_monotonic_known_counters():
    before = WorkerSliceMemory(1, 10, oom_events=4, oom_kill_events=2)
    after = WorkerSliceMemory(2, 10, oom_events=5, oom_kill_events=3)
    assert memory_event_deltas(before, after) == {"oom": 1, "oom_kill": 1}
    assert memory_event_deltas(before, WorkerSliceMemory(2, 10)) is None
    assert memory_event_deltas(after, before) is None
