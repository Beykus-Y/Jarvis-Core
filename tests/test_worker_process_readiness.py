import os
from dataclasses import replace
from datetime import timedelta

import pytest

from jarvis_core.agents.worker_process_readiness import SNAPSHOT, idle_process_evidence, process_view
from jarvis_core.agents.worker_protocol import atomic_write_json
from jarvis_core.runtime import JarvisRuntime
from jarvis_core.timeutil import utcnow


def service_tree(tmp_path, *, members="42\n", descendants="0"):
    membership = tmp_path / "membership"
    mount = tmp_path / "cgroups"
    service = mount / "jarvisworkers.slice/jarvis-core-worker.service"
    service.mkdir(parents=True)
    membership.write_text("0::/jarvisworkers.slice/jarvis-core-worker.service\n")
    (service / "cgroup.stat").write_text(f"nr_descendants {descendants}\n")
    (service / "cgroup.procs").write_text(members)
    return membership, mount, service


def test_idle_worker_reports_zero_and_unique_other_processes(tmp_path):
    membership, mount, service = service_tree(tmp_path)
    assert idle_process_evidence(pid=42, has_inflight=False, membership=membership, mount=mount) == (0, None)
    (service / "cgroup.procs").write_text("42\n80\n80\n93\n")
    assert idle_process_evidence(pid=42, has_inflight=False, membership=membership, mount=mount) == (2, None)
    assert idle_process_evidence(pid=42, has_inflight=True, membership=membership, mount=mount) == (
        None,
        "active_lane",
    )


def test_does_not_infer_membership_from_a_pid_or_unreadable_cgroup(tmp_path):
    membership, mount, service = service_tree(tmp_path, members="80\n")
    assert idle_process_evidence(pid=42, has_inflight=False, membership=membership, mount=mount) == (
        None,
        "ambiguous_membership",
    )
    (service / "cgroup.procs").unlink()
    assert idle_process_evidence(pid=42, has_inflight=False, membership=membership, mount=mount) == (
        None,
        "unreadable",
    )
    membership.write_text("0::/user.slice/jarvisworkers.slice/jarvis-core-worker.service\n")
    assert idle_process_evidence(pid=42, has_inflight=False, membership=membership, mount=mount) == (
        None,
        "unverified_service",
    )


def test_subgroup_and_oversized_process_list_are_unknown(tmp_path):
    membership, mount, service = service_tree(tmp_path, descendants="1")
    assert idle_process_evidence(pid=42, has_inflight=False, membership=membership, mount=mount) == (
        None,
        "subgroups_present",
    )
    (service / "cgroup.stat").write_text("nr_descendants 0\n")
    (service / "cgroup.procs").write_text("42\n" * 3000)
    assert idle_process_evidence(pid=42, has_inflight=False, membership=membership, mount=mount) == (
        None,
        "unreadable",
    )


def test_process_view_validates_freshness_identity_and_shape():
    identity = {"worker_epoch": "epoch-example", "pid": 42}
    observed = {
        **identity,
        "measured_at": utcnow().isoformat(),
        "other_process_count": 0,
        "reason": None,
    }
    assert process_view(observed, identity, 30)["other_process_count"] == 0
    assert process_view({**observed, "worker_epoch": "old"}, identity, 30)["status"] == "unknown"
    assert process_view({**observed, "pid": 83}, identity, 30)["status"] == "unknown"
    assert process_view({**observed, "other_process_count": False}, identity, 30)["status"] == "unknown"
    assert process_view({**observed, "other_process_count": 999999}, identity, 30)["status"] == "unknown"
    assert (
        process_view({**observed, "other_process_count": None, "reason": "active_lane"}, identity, 30)["reason"]
        == "active_lane"
    )
    stale = (utcnow() - timedelta(seconds=40)).isoformat()
    assert process_view({**observed, "measured_at": stale}, identity, 30)["other_process_count"] is None


@pytest.mark.asyncio
async def test_worker_report_is_visible_from_preflight_and_limits(settings, tmp_path, monkeypatch):
    worker_root = tmp_path / "worker"
    worker_root.mkdir()
    identity = {
        "worker_epoch": "epoch_" + "x" * 43,
        "pid": os.getpid(),
        "heartbeat_at": utcnow().isoformat(),
        "max_concurrency": settings.agent_max_concurrency,
        "cpu_limit": 2,
        "memory_limit_mb": 2048,
    }
    atomic_write_json(worker_root / "worker-identity.json", identity, root=worker_root)
    atomic_write_json(
        worker_root / SNAPSHOT,
        {
            "worker_epoch": identity["worker_epoch"],
            "pid": identity["pid"],
            "measured_at": identity["heartbeat_at"],
            "other_process_count": 2,
            "reason": None,
        },
        root=worker_root,
    )
    runtime = JarvisRuntime(replace(settings, worker_root=worker_root))
    await runtime.start()
    try:

        def preflight():
            return runtime.agents.preflight(project="demo", model="opencode/test-model")["resources"][
                "idle_service_processes"
            ]

        reported = preflight()
        assert reported["other_process_count"] == 2
        assert reported == runtime.agents.limits()["worker_runtime"]["idle_service_processes"]
        assert "pid" not in reported and "worker_epoch" not in reported
        monkeypatch.setattr(runtime.agents.repository, "list_active", lambda: [{}])
        assert preflight()["reason"] == "active_task"
        assert preflight()["other_process_count"] is None
    finally:
        await runtime.stop()
