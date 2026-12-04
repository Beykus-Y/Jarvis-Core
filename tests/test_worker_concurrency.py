from __future__ import annotations

import asyncio
import json
import os
import time
from dataclasses import replace
from pathlib import Path

import pytest
from conftest import FakeOpenCode, RunningWorker, agent_settings, make_git_project

from jarvis_core.agents.supervisor import AgentSupervisor
from jarvis_core.agents.worker import AgentWorker, WorkerConfig
from jarvis_core.agents.worker_admission import (
    check_system_worker_cgroup,
    read_capacity_lease,
    read_worker_state,
    write_capacity_lease,
    write_worker_state,
)
from jarvis_core.config import ConfigurationError
from jarvis_core.runtime import JarvisRuntime
from jarvis_core.timeutil import isoformat, utcnow


@pytest.fixture
def fake_opencode(tmp_path: Path):
    return FakeOpenCode(tmp_path / "fake-bin")


@pytest.fixture
def agent_cfg(settings, fake_opencode, tmp_path: Path):
    projects = tmp_path / "base-projects"
    make_git_project(projects, "demo")
    return agent_settings(settings, fake_opencode, projects)


def _isolated_settings(settings, fake, tmp_path: Path, *, capacity: int):
    root = tmp_path / "worker"
    projects = root / "projects"
    make_git_project(projects, "demo")
    return replace(
        settings,
        worker_root=root,
        executor_user="jarvis-exec",
        executor_group="jarvis-worker",
        projects_root=projects,
        worktrees_root=root / "worktrees",
        artifacts_root=root / "tasks",
        opencode_binary=str(fake.path),
        opencode_allowed_models=("opencode/test-model",),
        agent_max_concurrency=capacity,
        agent_min_timeout_seconds=1,
        agent_default_timeout_seconds=10,
        agent_max_timeout_seconds=30,
        agent_heartbeat_seconds=1,
        agent_stale_after_seconds=10,
        agent_export_session=False,
        supervisor_poll_seconds=0.05,
        worker_poll_seconds=0.05,
        worker_heartbeat_stale_seconds=10,
        worker_start_timeout_seconds=5,
    )


async def _wait_for(predicate, *, timeout: float = 10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("condition was not reached before timeout")


async def _wait_terminal(agents, task_id: str):
    terminal = {"completed", "failed", "interrupted", "cancelled"}
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        view = agents.status(task_id)
        if view["status"] in terminal:
            return view
        await asyncio.sleep(0.05)
    raise AssertionError(f"task {task_id} did not become terminal")


@pytest.mark.parametrize("capacity", [1, 2, 4])
@pytest.mark.asyncio
async def test_isolated_worker_capacity_bounds_overlap_and_queues_extra(capacity, agent_cfg, fake_opencode, tmp_path):
    cfg = _isolated_settings(agent_cfg, fake_opencode, tmp_path, capacity=capacity)
    active_dir = tmp_path / "active"
    fake_opencode.set_control(sleep_seconds=8.5, active_dir=str(active_dir))
    runtime = JarvisRuntime(cfg)
    await runtime.start()
    worker = RunningWorker(cfg)
    supervisor = AgentSupervisor(cfg)
    supervisor_task = asyncio.create_task(supervisor.run())
    try:
        worker.start(allow_test_cgroup=capacity > 1)
        await asyncio.sleep(0.3)
        tasks = [
            runtime.agents.start(
                project="demo", model="opencode/test-model", prompt=f"Concurrency fixture {i}", timeout_seconds=20
            )
            for i in range(capacity + 1)
        ]
        ids = [task["task_id"] for task in tasks]
        await _wait_for(lambda: len(list(active_dir.glob("*"))) == capacity)
        assert len(list(active_dir.glob("*"))) == capacity
        queued = runtime.agents.status(ids[-1])
        assert queued["status"] == "queued"
        # A fresh worker heartbeat with saturated capacity means queued work, not an unavailable executor.
        await asyncio.sleep(cfg.worker_start_timeout_seconds + 0.5)
        assert runtime.agents.status(ids[-1])["status"] == "queued"
        assert len(list(active_dir.glob("*"))) <= capacity
        for task_id in ids:
            view = await _wait_terminal(runtime.agents, task_id)
            assert view["status"] == "completed", view
    finally:
        supervisor._stop.set()
        await asyncio.wait_for(supervisor_task, timeout=30)
        worker.stop()
        await runtime.stop()


def test_agent_concurrency_configuration_rejects_above_four(agent_cfg):
    with pytest.raises(ConfigurationError, match="between 1 and 4"):
        replace(agent_cfg, agent_max_concurrency=5)


def _cgroup_fixture(tmp_path: Path, *, cpu: str = "200000 100000", memory: str = str(2 * 1024**3)) -> Path:
    root = tmp_path / "cgroup"
    root.mkdir()
    (root / "cgroup.controllers").write_text("cpu memory\n")
    slice_dir = root / "system.slice" / "jarvisworkers.slice"
    worker_dir = slice_dir / "jarvis-core-worker.service"
    worker_dir.mkdir(parents=True)
    (slice_dir / "worker.service").mkdir()
    (slice_dir / "cpu.max").write_text(cpu)
    (slice_dir / "memory.max").write_text(memory)
    return root


def test_cgroup_gate_accepts_only_expected_system_slice_with_bounded_ancestors(tmp_path):
    root = _cgroup_fixture(tmp_path)
    result = check_system_worker_cgroup(
        cgroup_text="0::/system.slice/jarvisworkers.slice/jarvis-core-worker.service\n", cgroup_root=root
    )
    assert result.allowed is True
    assert result.reason == "cgroup_ok"


@pytest.mark.parametrize(
    ("cgroup_text", "cpu", "memory", "reason"),
    [
        (
            "0::/user.slice/user-1000.slice/jarvisworkers.slice/worker.service\n",
            "200000 100000",
            str(2**31),
            "cgroup_wrong_slice",
        ),
        ("0::/system.slice/jarvisworkers.slice/worker.service\n", "max 100000", str(2**31), "cgroup_cpu_unlimited"),
        (
            "0::/system.slice/jarvisworkers.slice/worker.service\n",
            "300000 100000",
            str(2**31),
            "cgroup_cpu_over_budget",
        ),
        ("0::/system.slice/jarvisworkers.slice/worker.service\n", "200000 100000", "max", "cgroup_memory_unlimited"),
        (
            "0::/system.slice/jarvisworkers.slice/worker.service\n",
            "200000 100000",
            str(2**31 + 1),
            "cgroup_memory_over_budget",
        ),
        ("bad cgroup record\n", "200000 100000", str(2**31), "cgroup_malformed"),
    ],
)
def test_cgroup_gate_fails_closed(cgroup_text, cpu, memory, reason, tmp_path):
    root = _cgroup_fixture(tmp_path, cpu=cpu, memory=memory)
    result = check_system_worker_cgroup(cgroup_text=cgroup_text, cgroup_root=root)
    assert result.allowed is False
    assert result.reason == reason


def test_worker_admission_files_enforce_role_ownership_and_safe_fields(tmp_path):
    root = tmp_path / "worker"
    root.mkdir()
    uid = os.getuid()
    write_capacity_lease(root, 3)
    assert read_capacity_lease(root, maximum=4, allowed_uids={uid}) == 3
    assert read_capacity_lease(root, maximum=4, allowed_uids={uid + 100000}) == 1
    (root / "worker-capacity.json").write_text(
        '{"capacity":3,"expires_at":"2999-01-01T00:00:00Z","debug":"/host/path"}'
    )
    assert read_capacity_lease(root, maximum=4, allowed_uids={uid}) == 1
    (root / "worker-capacity.json").write_text('{"capacity":3,"expires_at":"2999-01-01T00:00:00Z"}')
    assert read_capacity_lease(root, maximum=4, allowed_uids={uid}) == 1
    (root / "worker-capacity.json").write_text('{"capacity":3,"expires_at":"2000-01-01T00:00:00Z"}')
    assert read_capacity_lease(root, maximum=4, allowed_uids={uid}) == 1

    write_worker_state(
        root,
        {
            "phase": "running",
            "heartbeat_at": isoformat(utcnow()),
            "capacity": 2,
            "capacity_reason": "cgroup_ok",
            "active_count": 1,
            "active_task_ids": ["task-1"],
            "queued_count": 0,
            "queued_task_ids": [],
        },
    )
    assert read_worker_state(root, allowed_uids={uid})["capacity"] == 2
    assert read_worker_state(root, allowed_uids={uid + 100000}) is None
    state = json.loads((root / "worker-state.json").read_text())
    state["active_task_ids"] = ["/host/path"]
    (root / "worker-state.json").write_text(json.dumps(state))
    assert read_worker_state(root, allowed_uids={uid}) is None
    state["active_task_ids"] = ["task-1"]
    state["heartbeat_at"] = "2999-01-01T00:00:00Z"
    (root / "worker-state.json").write_text(json.dumps(state))
    assert read_worker_state(root, allowed_uids={uid}) is None


@pytest.mark.asyncio
async def test_fresh_heartbeat_without_task_admission_times_out_bounded(agent_cfg, fake_opencode, tmp_path):
    cfg = _isolated_settings(agent_cfg, fake_opencode, tmp_path, capacity=2)
    cfg.worker_root.mkdir(parents=True, exist_ok=True)
    write_worker_state(
        cfg.worker_root,
        {
            "phase": "running",
            "heartbeat_at": isoformat(utcnow()),
            "capacity": 1,
            "capacity_reason": "cgroup_wrong_slice",
            "active_count": 0,
            "active_task_ids": [],
            "queued_count": 0,
            "queued_task_ids": [],
        },
    )
    runtime = JarvisRuntime(cfg)
    await runtime.start()
    supervisor = AgentSupervisor(cfg)
    supervisor_task = asyncio.create_task(supervisor.run())
    try:
        task = runtime.agents.start(
            project="demo", model="opencode/test-model", prompt="Never admitted fixture", timeout_seconds=20
        )
        finished = await _wait_terminal(runtime.agents, task["task_id"])
        assert finished["status"] == "failed", finished
        assert finished["stop_reason"] == "worker_admission_timeout", finished
    finally:
        supervisor._stop.set()
        await asyncio.wait_for(supervisor_task, timeout=30)


@pytest.mark.asyncio
async def test_lowering_capacity_keeps_running_jobs_and_blocks_new_admissions(agent_cfg, fake_opencode, tmp_path):
    cfg = _isolated_settings(agent_cfg, fake_opencode, tmp_path, capacity=2)
    active_dir = tmp_path / "active"
    fake_opencode.set_control(sleep_seconds=2.5, active_dir=str(active_dir))
    runtime = JarvisRuntime(cfg)
    await runtime.start()
    worker = RunningWorker(cfg)
    supervisor = AgentSupervisor(cfg)
    supervisor_task = asyncio.create_task(supervisor.run())
    try:
        worker.start(allow_test_cgroup=True)
        await asyncio.sleep(0.3)
        tasks = [
            runtime.agents.start(
                project="demo", model="opencode/test-model", prompt=f"Lower cap {i}", timeout_seconds=20
            )
            for i in range(4)
        ]
        ids = [task["task_id"] for task in tasks]
        await _wait_for(lambda: len(list(active_dir.glob("*"))) == 2)
        write_capacity_lease(cfg.worker_root, 1)
        await _wait_for(
            lambda: (state := read_worker_state(cfg.worker_root, allowed_uids={os.getuid()})) is not None
            and state["capacity"] == 1
        )
        state = read_worker_state(cfg.worker_root, allowed_uids={os.getuid()})
        assert state["active_count"] == 2
        assert len(list(active_dir.glob("*"))) == 2
        for task_id in ids:
            result = await _wait_terminal(runtime.agents, task_id)
            assert result["status"] == "completed", result
    finally:
        supervisor._stop.set()
        await asyncio.wait_for(supervisor_task, timeout=30)
        worker.stop()
        await runtime.stop()


def test_worker_restart_marks_uncertain_claim_interrupted_without_retry(tmp_path):
    root = tmp_path / "worker"
    task_dir = root / "tasks" / "already-claimed"
    task_dir.mkdir(parents=True)
    (task_dir / "launch.json").write_text("{}")
    (task_dir / "claimed").touch()
    worker = AgentWorker(WorkerConfig(worker_root=root, home=str(tmp_path / "home")))

    assert worker._run_spec(task_dir / "launch.json", task_dir) is True
    status = json.loads((task_dir / "status.json").read_text())
    assert status["state"] == "interrupted"
    assert status["stop_reason"] == "worker_restart"
    assert worker._run_spec(task_dir / "launch.json", task_dir) is False


@pytest.mark.asyncio
async def test_cancelling_one_isolated_task_leaves_peer_running(agent_cfg, fake_opencode, tmp_path):
    cfg = _isolated_settings(agent_cfg, fake_opencode, tmp_path, capacity=2)
    active_dir = tmp_path / "active"
    fake_opencode.set_control(sleep_seconds=3, active_dir=str(active_dir))
    runtime = JarvisRuntime(cfg)
    await runtime.start()
    worker = RunningWorker(cfg)
    supervisor = AgentSupervisor(cfg)
    supervisor_task = asyncio.create_task(supervisor.run())
    try:
        worker.start(allow_test_cgroup=True)
        await asyncio.sleep(0.3)
        tasks = [
            runtime.agents.start(
                project="demo", model="opencode/test-model", prompt=f"Cancel fixture {i}", timeout_seconds=20
            )
            for i in range(2)
        ]
        ids = [task["task_id"] for task in tasks]
        await _wait_for(lambda: len(list(active_dir.glob("*"))) == 2)
        runtime.agents.cancel(ids[0])
        cancelled = await _wait_terminal(runtime.agents, ids[0])
        assert cancelled["status"] == "cancelled"
        peer = runtime.agents.status(ids[1])
        assert peer["status"] in {"running", "completed"}
        finished_peer = await _wait_terminal(runtime.agents, ids[1])
        assert finished_peer["status"] == "completed", finished_peer
    finally:
        supervisor._stop.set()
        await asyncio.wait_for(supervisor_task, timeout=30)
        worker.stop()
        await runtime.stop()


@pytest.mark.asyncio
async def test_supervisor_shutdown_drains_to_one_without_cancelling_running_tasks(agent_cfg, fake_opencode, tmp_path):
    cfg = _isolated_settings(agent_cfg, fake_opencode, tmp_path, capacity=2)
    active_dir = tmp_path / "active"
    fake_opencode.set_control(sleep_seconds=1.5, active_dir=str(active_dir))
    runtime = JarvisRuntime(cfg)
    await runtime.start()
    worker = RunningWorker(cfg)
    supervisor = AgentSupervisor(cfg)
    supervisor_task = asyncio.create_task(supervisor.run())
    try:
        worker.start(allow_test_cgroup=True)
        await asyncio.sleep(0.3)
        tasks = [
            runtime.agents.start(
                project="demo", model="opencode/test-model", prompt=f"Drain task {i}", timeout_seconds=20
            )
            for i in range(3)
        ]
        ids = [task["task_id"] for task in tasks]
        await _wait_for(lambda: len(list(active_dir.glob("*"))) == 2)
        supervisor._stop.set()
        await asyncio.wait_for(supervisor_task, timeout=30)
        for task_id in ids[:2]:
            finished = await _wait_terminal(runtime.agents, task_id)
            assert finished["status"] == "completed", finished
        assert runtime.agents.status(ids[2])["status"] == "queued"
    finally:
        supervisor._stop.set()
        if not supervisor_task.done():
            await asyncio.wait_for(supervisor_task, timeout=30)
        worker.stop()
        await runtime.stop()


@pytest.mark.asyncio
async def test_bounded_supervisor_shutdown_leaves_started_job_for_recovery(
    agent_cfg, fake_opencode, tmp_path, monkeypatch
):
    import jarvis_core.agents.supervisor as supervisor_module

    monkeypatch.setattr(supervisor_module, "SUPERVISOR_DRAIN_TIMEOUT_SECONDS", 0.2)
    cfg = _isolated_settings(agent_cfg, fake_opencode, tmp_path, capacity=1)
    active_dir = tmp_path / "active"
    fake_opencode.set_control(sleep_seconds=2, active_dir=str(active_dir))
    runtime = JarvisRuntime(cfg)
    await runtime.start()
    worker = RunningWorker(cfg)
    first_supervisor = AgentSupervisor(cfg)
    first_task = asyncio.create_task(first_supervisor.run())
    recovered_supervisor = None
    recovered_supervisor_task = None
    try:
        worker.start()
        await asyncio.sleep(0.3)
        task = runtime.agents.start(
            project="demo",
            model="opencode/test-model",
            prompt="Keep running across supervisor stop",
            timeout_seconds=20,
        )
        task_id = task["task_id"]
        await _wait_for(lambda: len(list(active_dir.glob("*"))) == 1)
        first_supervisor._stop.set()
        await asyncio.wait_for(first_task, timeout=5)
        assert runtime.agents.status(task_id)["status"] == "running"
        assert len(list(active_dir.glob("*"))) == 1

        recovered_supervisor = AgentSupervisor(cfg)
        recovered_supervisor_task = asyncio.create_task(recovered_supervisor.run())
        finished = await _wait_terminal(runtime.agents, task_id)
        assert finished["status"] == "completed", finished
    finally:
        first_supervisor._stop.set()
        if not first_task.done():
            await asyncio.wait_for(first_task, timeout=10)
        if recovered_supervisor_task is not None:
            recovered_supervisor._stop.set()
            await asyncio.wait_for(recovered_supervisor_task, timeout=10)
        worker.stop()
        await runtime.stop()


@pytest.mark.asyncio
async def test_worker_service_stop_cancels_after_bounded_drain(agent_cfg, fake_opencode, tmp_path):
    cfg = _isolated_settings(agent_cfg, fake_opencode, tmp_path, capacity=1)
    active_dir = tmp_path / "active"
    fake_opencode.set_control(sleep_seconds=30, active_dir=str(active_dir))
    runtime = JarvisRuntime(cfg)
    await runtime.start()
    worker = RunningWorker(cfg)
    supervisor = AgentSupervisor(cfg)
    supervisor_task = asyncio.create_task(supervisor.run())
    try:
        worker.start(stop_timeout_seconds=13)
        await asyncio.sleep(0.3)
        task = runtime.agents.start(
            project="demo", model="opencode/test-model", prompt="Worker stop bound", timeout_seconds=30
        )
        await _wait_for(lambda: len(list(active_dir.glob("*"))) == 1)
        await asyncio.to_thread(worker.stop)
        finished = await _wait_terminal(runtime.agents, task["task_id"])
        assert finished["status"] == "interrupted", finished
        assert finished["stop_reason"] == "worker_shutdown", finished
    finally:
        supervisor._stop.set()
        await asyncio.wait_for(supervisor_task, timeout=30)
        worker.stop()
        await runtime.stop()
