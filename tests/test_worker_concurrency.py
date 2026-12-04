from __future__ import annotations

import asyncio
import json
import time
from dataclasses import replace
from pathlib import Path

import pytest
from conftest import FakeOpenCode, RunningWorker, agent_settings, make_git_project

from jarvis_core.agents.supervisor import AgentSupervisor
from jarvis_core.agents.worker import AgentWorker, WorkerConfig
from jarvis_core.config import ConfigurationError
from jarvis_core.runtime import JarvisRuntime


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
        worker.start()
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
        worker.start()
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
        worker.start()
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
