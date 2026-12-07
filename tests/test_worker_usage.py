from __future__ import annotations

import json
import os
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from conftest import FakeOpenCode, agent_settings, make_git_project

from jarvis_core.agents import worker as worker_module
from jarvis_core.agents.worker import AgentWorker, WorkerConfig
from jarvis_core.agents.worker_memory import WorkerSliceCpu, WorkerSliceMemory, WorkerSliceUsage
from jarvis_core.agents.worker_protocol import atomic_write_json
from jarvis_core.agents.worker_usage import (
    WORKER_USAGE_FILENAME,
    WORKER_USAGE_SOURCE,
    capture_worker_usage_snapshot,
    normalize_worker_shared_usage,
    snapshot_from_worker_usage,
)
from jarvis_core.runtime import JarvisRuntime
from jarvis_core.timeutil import isoformat, utcnow

EPOCH = "epoch_" + ("u" * 32)


@pytest.fixture
def usage_agent_cfg(settings, tmp_path):
    fake = FakeOpenCode(tmp_path / "fake-bin")
    projects = tmp_path / "projects"
    make_git_project(projects, "demo")
    return agent_settings(settings, fake, projects)


def _cgroup_fixture(tmp_path: Path, membership: str = "/jarvisworkers.slice/jarvis-core-worker.service"):
    mount = tmp_path / "sys" / "fs" / "cgroup"
    slice_root = mount / "jarvisworkers.slice"
    slice_root.mkdir(parents=True, exist_ok=True)
    member = mount / membership.lstrip("/")
    member.mkdir(parents=True, exist_ok=True)
    (slice_root / "cpu.max").write_text("200000 100000\n", encoding="ascii")
    (slice_root / "cpu.stat").write_text(
        "usage_usec 123456\nnr_periods 20\nnr_throttled 3\nthrottled_usec 4500\n",
        encoding="ascii",
    )
    (slice_root / "memory.current").write_text("343932928\n", encoding="ascii")
    (slice_root / "memory.max").write_text("2147483648\n", encoding="ascii")
    (slice_root / "memory.events").write_text("low 0\nhigh 0\nmax 0\noom 2\noom_kill 1\n", encoding="ascii")
    proc_cgroup = tmp_path / "proc" / "self" / "cgroup"
    proc_cgroup.parent.mkdir(parents=True)
    proc_cgroup.write_text(f"0::{membership}\n", encoding="ascii")
    return proc_cgroup, mount, slice_root


def _usage(now: datetime | None = None) -> WorkerSliceUsage:
    return WorkerSliceUsage(
        measured_at=isoformat(now or utcnow()),
        cpu=WorkerSliceCpu(
            configured_quota_usec=200000,
            period_usec=100000,
            observed_usage_usec=123456,
            nr_periods=20,
            nr_throttled=3,
            throttled_usec=4500,
        ),
        memory=WorkerSliceMemory(
            current_bytes=343932928,
            maximum_bytes=2147483648,
            oom_events=2,
            oom_kill_events=1,
            events={"low": 0, "high": 0, "max": 0, "oom": 2, "oom_kill": 1},
        ),
    )


def _snapshot(now: datetime | None = None) -> dict:
    return snapshot_from_worker_usage(_usage(now), worker_epoch=EPOCH, pid=os.getpid())


def test_worker_snapshot_reads_configured_and_current_shared_cgroup_evidence(tmp_path):
    proc_cgroup, mount, _ = _cgroup_fixture(tmp_path)
    now = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)

    snapshot = capture_worker_usage_snapshot(
        worker_epoch=EPOCH,
        pid=os.getpid(),
        proc_cgroup=proc_cgroup,
        cgroup_mount=mount,
        now=now,
    )

    assert snapshot["status"] == "observed"
    assert snapshot["source"] == WORKER_USAGE_SOURCE
    assert snapshot["scope"] == "shared_worker_slice"
    assert snapshot["measured_at"] == "2026-12-07T12:00:00.000Z"
    assert snapshot["cpu"] == {
        "configured_limit": 2.0,
        "configured_quota_usec": 200000,
        "period_usec": 100000,
        "observed_usage_usec": 123456,
        "nr_periods": 20,
        "nr_throttled": 3,
        "throttled_usec": 4500,
    }
    assert snapshot["memory"] == {
        "configured_limit_bytes": 2147483648,
        "observed_bytes": 343932928,
        "oom_events": 2,
        "oom_kill_events": 1,
        "events": {"low": 0, "high": 0, "max": 0, "oom": 2, "oom_kill": 1},
    }


HUGE_CGROUP_COUNTER = "9" * 400


@pytest.mark.parametrize(
    ("filename", "contents"),
    [
        ("cpu.max", "not-a-quota\n"),
        ("cpu.stat", "usage_usec nope\n"),
        ("cpu.stat", "usage_usec 1\nnr_throttled nope\n"),
        ("memory.current", "NaN\n"),
        ("memory.max", "max\n"),
        ("cpu.max", f"{HUGE_CGROUP_COUNTER} 100000\n"),
        ("cpu.stat", f"usage_usec {HUGE_CGROUP_COUNTER}\n"),
        ("memory.events", f"oom {HUGE_CGROUP_COUNTER}\n"),
    ],
)
def test_worker_snapshot_marks_missing_or_malformed_cgroup_values_unknown(tmp_path, filename, contents):
    proc_cgroup, mount, root = _cgroup_fixture(tmp_path)
    (root / filename).write_text(contents, encoding="ascii")

    snapshot = capture_worker_usage_snapshot(
        worker_epoch=EPOCH,
        pid=os.getpid(),
        proc_cgroup=proc_cgroup,
        cgroup_mount=mount,
    )

    assert snapshot["status"] == "unknown"
    assert snapshot["reason"] == "cgroup_unavailable"
    assert snapshot["cpu"] is None
    assert snapshot["memory"] is None


def test_worker_snapshot_rejects_unbounded_dataclass_counters():
    usage = _usage()
    oversized_cpu = replace(usage.cpu, configured_quota_usec=10**400)
    snapshot = snapshot_from_worker_usage(
        replace(usage, cpu=oversized_cpu),
        worker_epoch=EPOCH,
        pid=os.getpid(),
    )

    assert snapshot["status"] == "unknown"
    assert snapshot["reason"] == "cgroup_unavailable"
    assert snapshot["cpu"] is None
    assert snapshot["memory"] is None


def test_worker_snapshot_is_unknown_outside_the_verified_shared_slice(tmp_path):
    proc_cgroup, mount, _ = _cgroup_fixture(tmp_path, "/system.slice/worker.service")

    snapshot = capture_worker_usage_snapshot(
        worker_epoch=EPOCH,
        pid=os.getpid(),
        proc_cgroup=proc_cgroup,
        cgroup_mount=mount,
    )

    assert snapshot["status"] == "unknown"
    assert snapshot["cpu"] is None
    assert snapshot["memory"] is None


def test_control_normalizes_fresh_worker_snapshot_read_only():
    now = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
    snapshot = _snapshot(now)

    usage = normalize_worker_shared_usage(
        snapshot,
        worker_epoch=EPOCH,
        worker_pid=os.getpid(),
        stale_after_seconds=30,
        now=now,
    )

    assert usage["status"] == "observed"
    assert usage["evidence"] == "worker_cgroup_v2"
    assert usage["source"] == WORKER_USAGE_SOURCE
    assert usage["scope"] == "shared_worker_slice"
    assert usage["measured_at"] == "2026-12-07T12:00:00.000Z"
    assert usage["freshness"] == "fresh"
    assert usage["age_seconds"] == 0.0
    assert usage["cpu"]["configured_limit"] == 2.0
    assert usage["cpu"]["nr_throttled"] == 3
    assert usage["memory"]["observed_bytes"] == 343932928
    assert usage["memory"]["oom_kill_events"] == 1


def test_control_marks_old_snapshot_stale_but_keeps_last_worker_evidence():
    now = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
    snapshot = _snapshot(now - timedelta(seconds=31))

    usage = normalize_worker_shared_usage(
        snapshot,
        worker_epoch=EPOCH,
        worker_pid=os.getpid(),
        stale_after_seconds=30,
        now=now,
    )

    assert usage["status"] == "stale"
    assert usage["evidence"] == "worker_reported_stale"
    assert usage["freshness"] == "stale"
    assert usage["measured_at"] == "2026-12-07T11:59:29.000Z"
    assert usage["cpu"]["observed_usage_usec"] == 123456
    assert usage["memory"]["oom_events"] == 2


@pytest.mark.parametrize(
    ("section", "field"),
    [
        ("cpu", "configured_quota_usec"),
        ("cpu", "period_usec"),
        ("cpu", "nr_periods"),
        ("memory", "configured_limit_bytes"),
        ("memory", "events"),
    ],
)
def test_control_rejects_unbounded_worker_counters_as_unknown(section, field):
    now = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
    kwargs = {
        "worker_epoch": EPOCH,
        "worker_pid": os.getpid(),
        "stale_after_seconds": 30,
        "now": now,
    }
    snapshot = _snapshot(now)
    if field == "events":
        snapshot[section][field]["oom"] = 10**400
    else:
        snapshot[section][field] = 10**400

    normalized = normalize_worker_shared_usage(snapshot, **kwargs)

    assert normalized["status"] == "unknown"
    assert normalized["evidence"] == "invalid_worker_snapshot"
    assert normalized["cpu"] is None
    assert normalized["memory"] is None


def test_control_treats_missing_malformed_mismatched_and_future_snapshots_as_unknown():
    now = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
    kwargs = {
        "worker_epoch": EPOCH,
        "worker_pid": os.getpid(),
        "stale_after_seconds": 30,
        "now": now,
    }

    missing = normalize_worker_shared_usage(None, **kwargs)
    assert missing["status"] == "unknown"
    assert missing["evidence"] == "missing"
    assert missing["cpu"] is None
    assert missing["memory"] is None

    future = normalize_worker_shared_usage(_snapshot(now + timedelta(seconds=60)), **kwargs)
    assert future["status"] == "unknown"
    assert future["evidence"] == "future_timestamp"

    invalid_time = _snapshot(now)
    invalid_time["measured_at"] = "not-a-timestamp"
    assert normalize_worker_shared_usage(invalid_time, **kwargs)["evidence"] == "invalid_timestamp"

    wrong_epoch = _snapshot(now)
    wrong_epoch["worker_epoch"] = "epoch_" + ("x" * 32)
    assert normalize_worker_shared_usage(wrong_epoch, **kwargs)["evidence"] == "worker_epoch_mismatch"

    wrong_pid = _snapshot(now)
    wrong_pid["pid"] = os.getpid() + 1
    assert normalize_worker_shared_usage(wrong_pid, **kwargs)["evidence"] == "worker_pid_mismatch"

    bad_cpu = _snapshot(now)
    bad_cpu["cpu"]["observed_usage_usec"] = "123"
    assert normalize_worker_shared_usage(bad_cpu, **kwargs)["evidence"] == "invalid_worker_snapshot"

    bad_memory = _snapshot(now)
    bad_memory["memory"]["observed_bytes"] = 2147483649
    assert normalize_worker_shared_usage(bad_memory, **kwargs)["evidence"] == "invalid_worker_snapshot"

    bad_events = _snapshot(now)
    bad_events["memory"]["events"]["oom"] = -1
    assert normalize_worker_shared_usage(bad_events, **kwargs)["evidence"] == "invalid_worker_snapshot"

    worker_unknown = _snapshot(now)
    worker_unknown["status"] = "unknown"
    worker_unknown["reason"] = "cgroup_unavailable"
    worker_unknown["cpu"] = None
    worker_unknown["memory"] = None
    normalized = normalize_worker_shared_usage(worker_unknown, **kwargs)
    assert normalized["status"] == "unknown"
    assert normalized["evidence"] == "worker_cgroup_unavailable"
    assert normalized["reason"] == "cgroup_unavailable"


@pytest.mark.parametrize(
    ("usage", "field", "value"),
    [
        (_usage(), "cpu", replace(_usage().cpu, observed_usage_usec=10**400)),
        (_usage(), "memory", replace(_usage().memory, current_bytes=10**400)),
        (_usage(), "memory", replace(_usage().memory, events={"oom": 10**400})),
    ],
)
def test_worker_rejects_unbounded_typed_cgroup_values(usage, field, value):
    invalid = replace(usage, **{field: value})

    snapshot = snapshot_from_worker_usage(invalid, worker_epoch=EPOCH, pid=os.getpid())

    assert snapshot["status"] == "unknown"
    assert snapshot["reason"] == "cgroup_unavailable"


def test_worker_rejects_memory_limit_above_shared_budget():
    usage = replace(_usage(), memory=replace(_usage().memory, maximum_bytes=2**64 - 1))

    snapshot = snapshot_from_worker_usage(usage, worker_epoch=EPOCH, pid=os.getpid())

    assert snapshot["status"] == "unknown"
    assert snapshot["reason"] == "cgroup_unavailable"


@pytest.mark.parametrize(
    ("section", "key"),
    [
        ("cpu", "configured_quota_usec"),
        ("cpu", "period_usec"),
        ("cpu", "observed_usage_usec"),
        ("memory", "configured_limit_bytes"),
        ("memory", "observed_bytes"),
    ],
)
def test_control_normalizer_keeps_unbounded_optional_evidence_unknown(section, key):
    snapshot = _snapshot()
    snapshot[section][key] = 10**400

    normalized = normalize_worker_shared_usage(
        snapshot,
        worker_epoch=EPOCH,
        worker_pid=os.getpid(),
        stale_after_seconds=30,
        now=datetime.fromisoformat(snapshot["measured_at"].replace("Z", "+00:00")),
    )

    assert normalized["status"] == "unknown"
    assert normalized["evidence"] == "invalid_worker_snapshot"

def test_control_marks_snapshot_stale_when_worker_is_not_running():
    now = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)

    usage = normalize_worker_shared_usage(
        _snapshot(now),
        worker_epoch=EPOCH,
        worker_pid=os.getpid(),
        stale_after_seconds=30,
        now=now,
        worker_running=False,
    )

    assert usage["status"] == "stale"
    assert usage["evidence"] == "worker_not_running"
    assert usage["freshness"] == "stale"


@pytest.mark.asyncio
async def test_limits_and_preflight_surface_fresh_worker_shared_usage(usage_agent_cfg, tmp_path):
    worker_root = tmp_path / "worker-usage"
    worker_root.mkdir()
    cfg = replace(
        usage_agent_cfg,
        worker_root=worker_root,
        agent_max_concurrency=2,
        worker_heartbeat_stale_seconds=30,
    )
    runtime = JarvisRuntime(cfg)
    await runtime.start()
    try:
        identity = {
            "worker_epoch": EPOCH,
            "pid": os.getpid(),
            "heartbeat_at": isoformat(utcnow()),
            "max_concurrency": 2,
            "cpu_limit": 2,
            "memory_limit_mb": 2048,
        }
        atomic_write_json(worker_root / "worker-identity.json", identity, root=worker_root, mode=0o660)
        atomic_write_json(worker_root / WORKER_USAGE_FILENAME, _snapshot(), root=worker_root, mode=0o660)

        limits = runtime.agents.limits()
        usage = limits["resource_limits"]["worker_shared_usage"]
        assert usage["status"] == "observed"
        assert usage["evidence"] == "worker_cgroup_v2"
        assert usage["cpu"]["configured_limit"] == 2.0
        assert usage["cpu"]["observed_usage_usec"] == 123456
        assert usage["memory"]["configured_limit_bytes"] == 2147483648
        assert usage["memory"]["observed_bytes"] == 343932928
        assert usage["memory"]["oom_events"] == 2
        assert usage["cpu"]["nr_throttled"] == 3
        assert limits["worker_runtime"]["worker_shared_usage"] == usage

        preflight = runtime.agents.preflight(project="demo", model="opencode/test-model")
        preflight_usage = preflight["resources"]["worker_shared_budget"]
        assert preflight_usage["status"] == usage["status"]
        assert preflight_usage["evidence"] == usage["evidence"]
        assert preflight_usage["measured_at"] == usage["measured_at"]
        assert preflight_usage["cpu"] == usage["cpu"]
        assert preflight_usage["memory"] == usage["memory"]
        assert preflight["resources"]["worker_shared_usage"] == preflight_usage
        assert preflight["resources"]["observed_control_process"]["cgroup_scope"] == "control_process_cgroup"

        old = _snapshot(utcnow() - timedelta(seconds=60))
        atomic_write_json(worker_root / WORKER_USAGE_FILENAME, old, root=worker_root, mode=0o660)
        assert runtime.agents.limits()["resource_limits"]["worker_shared_usage"]["status"] == "stale"
        assert (
            runtime.agents.preflight(project="demo", model="opencode/test-model")["resources"]["worker_shared_budget"][
                "status"
            ]
            == "stale"
        )

        (worker_root / WORKER_USAGE_FILENAME).unlink()
        missing = runtime.agents.limits()["resource_limits"]["worker_shared_usage"]
        assert missing["status"] == "unknown"
        assert missing["evidence"] == "missing"
        assert missing["cpu"] is None

        embedded_identity = {**identity, "worker_shared_usage": _snapshot()}
        atomic_write_json(worker_root / "worker-identity.json", embedded_identity, root=worker_root, mode=0o660)
        embedded = runtime.agents.limits()["resource_limits"]["worker_shared_usage"]
        assert embedded["status"] == "observed"
        atomic_write_json(worker_root / "worker-identity.json", identity, root=worker_root, mode=0o660)

        malformed_snapshot = _snapshot()
        malformed_snapshot["cpu"] = None
        atomic_write_json(
            worker_root / WORKER_USAGE_FILENAME,
            malformed_snapshot,
            root=worker_root,
            mode=0o660,
        )
        malformed = runtime.agents.limits()["resource_limits"]["worker_shared_usage"]
        assert malformed["status"] == "unknown"
        assert malformed["evidence"] == "invalid_worker_snapshot"

        oversized_snapshot = _snapshot()
        oversized_snapshot["cpu"]["configured_quota_usec"] = 10**400
        atomic_write_json(
            worker_root / WORKER_USAGE_FILENAME,
            oversized_snapshot,
            root=worker_root,
            mode=0o660,
        )
        oversized = runtime.agents.limits()["resource_limits"]["worker_shared_usage"]
        assert oversized["status"] == "unknown"
        assert oversized["evidence"] == "invalid_worker_snapshot"
    finally:
        await runtime.stop()


def test_worker_publishes_and_removes_snapshot_with_identity_heartbeat(tmp_path, monkeypatch):
    worker_root = tmp_path / "worker"
    worker_root.mkdir(mode=0o770)
    os.chmod(worker_root, 0o770)
    worker = AgentWorker(
        WorkerConfig(
            worker_root=worker_root,
            home=str(tmp_path / "home"),
            heartbeat_seconds=1,
            max_concurrency=1,
        )
    )
    monkeypatch.setattr(
        worker_module,
        "capture_worker_usage_snapshot",
        lambda **kwargs: snapshot_from_worker_usage(
            _usage(),
            worker_epoch=kwargs["worker_epoch"],
            pid=kwargs["pid"],
        ),
    )

    worker._write_worker_identity()

    identity = worker_root / "worker-identity.json"
    snapshot_path = worker_root / WORKER_USAGE_FILENAME
    assert identity.exists()
    assert snapshot_path.exists()
    snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
    assert snapshot["worker_epoch"] == worker._worker_epoch
    assert snapshot["pid"] == os.getpid()
    assert snapshot["status"] == "observed"

    worker._remove_worker_identity()
    assert not identity.exists()
    assert not snapshot_path.exists()
