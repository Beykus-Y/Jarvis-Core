from __future__ import annotations

import json
import os
import signal
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from jarvis_core.agents import worker as worker_module
from jarvis_core.agents.worker import AgentWorker, UsageLimitsObservation, WorkerConfig
from jarvis_core.agents.worker_memory import WorkerMemoryUnavailable, WorkerSliceMemory
from jarvis_core.agents.worker_protocol import build_spec
from jarvis_core.agents.worker_reservation import (
    make_reservation_request,
    read_reservation_ack,
    read_reservation_request,
    write_reservation_request,
)
from jarvis_core.config import Settings
from jarvis_core.errors import ConfigurationError


def _wait_for(predicate, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("condition was not reached before timeout")


def _write_launch(
    worker_root: Path,
    task_id: str,
    executable: Path,
    *,
    seconds: float = 0.2,
    reservation_bytes: int | None = None,
) -> Path:
    task_dir = worker_root / "tasks" / task_id
    workdir = worker_root / "worktrees" / task_id
    task_dir.mkdir(parents=True)
    workdir.mkdir(parents=True)
    spec = build_spec(
        task={"id": task_id, "run_id": f"run_{task_id}"},
        argv=[sys.executable, str(executable), str(seconds), f"ses_{task_id}"],
        cwd=workdir,
        task_dir=task_dir,
        timeout_seconds=10,
    )
    (task_dir / "launch.json").write_text(json.dumps(spec), encoding="utf-8")
    if reservation_bytes is not None:
        request = make_reservation_request(
            task_id=task_id,
            run_id=f"run_{task_id}",
            reservation_bytes=reservation_bytes,
        )
        write_reservation_request(worker_root, request)
    return task_dir


def _fake_slice_memory():
    return WorkerSliceMemory(current_bytes=300 * 1024 * 1024, maximum_bytes=2 * 1024 * 1024 * 1024)


def test_multi_slot_control_uid_comes_from_fixed_control_account_not_worker_spool(tmp_path, monkeypatch):
    worker_root = tmp_path / "worker"
    worker_root.mkdir()
    # Model the installed ownership contract: worker owns the shared root,
    # while reservation files are written by jarvis-core.
    worker = AgentWorker(WorkerConfig(worker_root=worker_root, home=str(tmp_path / "home"), max_concurrency=2))
    expected_control_uid = os.getuid() + 100_000
    monkeypatch.setattr(worker_module.pwd, "getpwnam", lambda name: SimpleNamespace(pw_uid=expected_control_uid))

    assert worker._reservation_control_uid() == expected_control_uid
    assert worker._reservation_control_uid() != worker_root.stat().st_uid


def test_multi_slot_worker_fails_closed_without_fixed_control_account(tmp_path, monkeypatch):
    worker = AgentWorker(WorkerConfig(worker_root=tmp_path, home=str(tmp_path / "home"), max_concurrency=2))

    def missing_account(_name):
        raise KeyError("jarvis-core")

    monkeypatch.setattr(worker_module.pwd, "getpwnam", missing_account)
    with pytest.raises(RuntimeError, match="requires the jarvis-core control account"):
        worker._reservation_control_uid()


def _fake_opencode(path: Path) -> Path:
    path.write_text(
        """import json, sys, time
delay, session = float(sys.argv[1]), sys.argv[2]
print(json.dumps({"type":"step_start","sessionID":session,"part":{"type":"step-start"}}), flush=True)
time.sleep(delay)
print(json.dumps({"type":"text","sessionID":session,"part":{"type":"text","text":"done"}}), flush=True)
print(json.dumps({"type":"step_finish","sessionID":session,"part":{"type":"step-finish","reason":"stop","cost":0,"tokens":{"input":1,"output":1}}}), flush=True)
""",
        encoding="utf-8",
    )
    return path


def test_worker_runs_at_most_configured_lanes_and_keeps_cancel_scoped_to_task(tmp_path, monkeypatch):
    worker_root = tmp_path / "worker"
    worktrees = worker_root / "worktrees"
    worktrees.mkdir(parents=True)
    executable = _fake_opencode(tmp_path / "fake-opencode.py")
    tasks = [
        _write_launch(worker_root, "agent_01", executable, seconds=3.0, reservation_bytes=768 * 1024 * 1024),
        _write_launch(worker_root, "agent_02", executable, seconds=4.0, reservation_bytes=768 * 1024 * 1024),
        _write_launch(worker_root, "agent_03", executable, seconds=0.2, reservation_bytes=768 * 1024 * 1024),
    ]
    worker = AgentWorker(
        WorkerConfig(
            worker_root=worker_root,
            home=str(tmp_path / "home"),
            poll_seconds=0.01,
            heartbeat_seconds=1,
            cancel_grace_seconds=1,
            max_concurrency=2,
            reservation_control_uid=os.getuid(),
        )
    )
    monkeypatch.setattr(
        worker,
        "_usage_limits",
        lambda *_args: UsageLimitsObservation("test", "unavailable", None),
    )
    monkeypatch.setattr(worker, "_export_session", lambda *_args: False)
    monkeypatch.setattr(worker_module, "read_worker_slice_memory", _fake_slice_memory)
    monkeypatch.setattr(signal, "signal", lambda *_args: None)
    runner = threading.Thread(target=worker.run, daemon=True)
    runner.start()

    try:
        _wait_for(lambda: all((task / "started.json").exists() for task in tasks[:2]))
        assert not (tasks[2] / "claimed").exists()

        (tasks[0] / "cancel").write_text("cancelled\n", encoding="utf-8")
        _wait_for(lambda: (tasks[0] / "status.json").exists())
        _wait_for(lambda: (tasks[2] / "started.json").exists())

        # The second lane is still running while the released slot starts task three.
        assert not (tasks[1] / "status.json").exists()
        _wait_for(lambda: all((task / "status.json").exists() for task in tasks), timeout=8)
        statuses = [json.loads((task / "status.json").read_text(encoding="utf-8")) for task in tasks]
        assert [status["state"] for status in statuses] == ["cancelled", "completed", "completed"]
        assert len({status["child_pid"] for status in statuses}) == 3
        assert len({status["worker_pid"] for status in statuses}) == 1
    finally:
        worker._stop.set()
        runner.join(timeout=5)
    assert not runner.is_alive()


def test_worker_claims_no_fourth_task_when_three_lanes_are_active(tmp_path, monkeypatch):
    worker_root = tmp_path / "worker"
    (worker_root / "worktrees").mkdir(parents=True)
    executable = _fake_opencode(tmp_path / "fake-opencode.py")
    tasks = [
        _write_launch(
            worker_root,
            f"agent_{index:02d}",
            executable,
            seconds=5.0,
            reservation_bytes=128 * 1024 * 1024,
        )
        for index in range(1, 5)
    ]
    worker = AgentWorker(
        WorkerConfig(
            worker_root=worker_root,
            home=str(tmp_path / "home"),
            poll_seconds=0.01,
            heartbeat_seconds=1,
            cancel_grace_seconds=1,
            max_concurrency=3,
            reservation_bytes=128 * 1024 * 1024,
            memory_safety_margin_bytes=0,
            reservation_control_uid=os.getuid(),
        )
    )
    monkeypatch.setattr(
        worker,
        "_usage_limits",
        lambda *_args: UsageLimitsObservation("test", "unavailable", None),
    )
    monkeypatch.setattr(worker, "_export_session", lambda *_args: False)
    monkeypatch.setattr(worker_module, "read_worker_slice_memory", _fake_slice_memory)
    monkeypatch.setattr(signal, "signal", lambda *_args: None)
    runner = threading.Thread(target=worker.run, daemon=True)
    runner.start()

    try:
        _wait_for(lambda: all((task / "started.json").exists() for task in tasks[:3]))
        assert not (tasks[3] / "claimed").exists()
        assert not (tasks[3] / "started.json").exists()
    finally:
        worker._stop.set()
        runner.join(timeout=5)
    assert not runner.is_alive()
    for task in tasks[:3]:
        status = json.loads((task / "status.json").read_text(encoding="utf-8"))
        assert status["state"] == "interrupted"
    queued_status = json.loads((tasks[3] / "status.json").read_text(encoding="utf-8"))
    assert queued_status["state"] == "interrupted"
    assert queued_status["child_pid"] is None
    assert not (tasks[3] / "claimed").exists()


def test_worker_drain_stops_active_lanes_and_finalizes_queued_specs(tmp_path, monkeypatch):
    worker_root = tmp_path / "worker"
    (worker_root / "worktrees").mkdir(parents=True)
    executable = _fake_opencode(tmp_path / "fake-opencode.py")
    tasks = [
        _write_launch(worker_root, "agent_01", executable, seconds=30.0, reservation_bytes=768 * 1024 * 1024),
        _write_launch(worker_root, "agent_02", executable, seconds=30.0, reservation_bytes=768 * 1024 * 1024),
        _write_launch(worker_root, "agent_03", executable, seconds=30.0, reservation_bytes=768 * 1024 * 1024),
    ]
    worker = AgentWorker(
        WorkerConfig(
            worker_root=worker_root,
            home=str(tmp_path / "home"),
            poll_seconds=0.01,
            heartbeat_seconds=1,
            cancel_grace_seconds=1,
            max_concurrency=2,
            reservation_control_uid=os.getuid(),
        )
    )
    monkeypatch.setattr(
        worker,
        "_usage_limits",
        lambda *_args: UsageLimitsObservation("test", "unavailable", None),
    )
    monkeypatch.setattr(worker, "_export_session", lambda *_args: False)
    monkeypatch.setattr(worker_module, "read_worker_slice_memory", _fake_slice_memory)
    monkeypatch.setattr(signal, "signal", lambda *_args: None)
    runner = threading.Thread(target=worker.run, daemon=True)
    runner.start()

    _wait_for(lambda: all((task / "started.json").exists() for task in tasks[:2]))
    worker._stop.set()
    runner.join(timeout=4)

    assert not runner.is_alive()
    statuses = [json.loads((task / "status.json").read_text(encoding="utf-8")) for task in tasks[:2]]
    assert [status["state"] for status in statuses] == ["interrupted", "interrupted"]
    queued_status = json.loads((tasks[2] / "status.json").read_text(encoding="utf-8"))
    assert queued_status["state"] == "interrupted"
    assert queued_status["child_pid"] is None
    assert not (tasks[2] / "claimed").exists()


def test_worker_does_not_spawn_a_task_already_cancelled_in_the_spool(tmp_path, monkeypatch):
    worker_root = tmp_path / "worker"
    task_dir = _write_launch(
        worker_root,
        "agent_cancelled_before_start",
        _fake_opencode(tmp_path / "fake-opencode.py"),
    )
    (task_dir / "cancel").write_text("cancelled\n", encoding="utf-8")
    worker = AgentWorker(WorkerConfig(worker_root=worker_root, home=str(tmp_path / "home")))
    monkeypatch.setattr(
        worker,
        "_usage_limits",
        lambda *_args: pytest.fail("cancelled task must not probe or spawn the provider"),
    )

    worker._run_spec(task_dir / "launch.json", task_dir)

    status = json.loads((task_dir / "status.json").read_text(encoding="utf-8"))
    assert status["state"] == "cancelled"
    assert not (task_dir / "started.json").exists()


def test_worker_waits_for_headroom_and_rechecks_before_spawn(tmp_path, monkeypatch):
    worker_root = tmp_path / "worker"
    (worker_root / "worktrees").mkdir(parents=True)
    task_dir = _write_launch(
        worker_root,
        "agent_pressure",
        _fake_opencode(tmp_path / "fake-opencode.py"),
        reservation_bytes=768 * 1024 * 1024,
    )
    worker = AgentWorker(WorkerConfig(worker_root=worker_root, home=str(tmp_path / "home"), max_concurrency=2))
    worker._control_uid = os.stat(worker_root).st_uid
    observed = [WorkerSliceMemory(1900 * 1024 * 1024, 2 * 1024 * 1024 * 1024)]
    monkeypatch.setattr(worker_module, "read_worker_slice_memory", lambda: observed[0])
    request = make_reservation_request(
        task_id="agent_pressure",
        run_id="run_agent_pressure",
        reservation_bytes=768 * 1024 * 1024,
    )
    write_reservation_request(worker_root, request)

    worker._service_reservations()
    ack = read_reservation_ack(worker_root, request, allowed_uids={os.getuid()})
    assert ack is not None and ack["state"] == "rejected" and ack["reason"] == "memory_pressure"

    observed[0] = WorkerSliceMemory(300 * 1024 * 1024, 2 * 1024 * 1024 * 1024)
    worker._service_reservations()
    ack = read_reservation_ack(worker_root, request, allowed_uids={os.getuid()})
    assert ack is not None and ack["state"] == "reserved"

    observed[0] = WorkerSliceMemory(1900 * 1024 * 1024, 2 * 1024 * 1024 * 1024)
    monkeypatch.setattr(
        worker,
        "_usage_limits",
        lambda *_args: UsageLimitsObservation("test", "unavailable", None),
    )
    monkeypatch.setattr(worker, "_export_session", lambda *_args: False)
    monkeypatch.setattr(
        worker_module.subprocess,
        "Popen",
        lambda **_kwargs: pytest.fail("provider must not spawn after the final memory check fails"),
    )

    worker._run_spec(task_dir / "launch.json", task_dir)

    status = json.loads((task_dir / "status.json").read_text(encoding="utf-8"))
    assert status["state"] == "deferred"
    assert status["stop_reason"] == "worker_memory_pressure"
    assert not (task_dir / "started.json").exists()


def test_worker_rejects_unknown_memory_observation_without_claim_or_spawn(tmp_path, monkeypatch):
    worker_root = tmp_path / "worker"
    (worker_root / "worktrees").mkdir(parents=True)
    task_dir = _write_launch(
        worker_root,
        "agent_unknown_memory",
        _fake_opencode(tmp_path / "fake-opencode.py"),
        reservation_bytes=128 * 1024 * 1024,
    )
    worker = AgentWorker(WorkerConfig(worker_root=worker_root, home=str(tmp_path / "home"), max_concurrency=2))
    worker._control_uid = os.stat(worker_root).st_uid

    def unavailable():
        raise WorkerMemoryUnavailable("fixture observation unavailable")

    monkeypatch.setattr(worker_module, "read_worker_slice_memory", unavailable)
    worker._service_reservations()
    request = read_reservation_request(worker_root, "agent_unknown_memory", allowed_uids={os.getuid()})
    assert request is not None
    ack = read_reservation_ack(worker_root, request, allowed_uids={os.getuid()})
    assert ack is not None and ack["state"] == "rejected" and ack["reason"] == "memory_unknown"
    assert not (task_dir / "claimed").exists()
    assert not (task_dir / "started.json").exists()


def test_worker_restart_invalidates_old_worker_epoch_ack(tmp_path, monkeypatch):
    worker_root = tmp_path / "worker"
    task_dir = worker_root / "tasks" / "agent_restart"
    task_dir.mkdir(parents=True)
    request = make_reservation_request(
        task_id="agent_restart",
        run_id="run_agent_restart",
        reservation_bytes=128 * 1024 * 1024,
    )
    write_reservation_request(worker_root, request)
    monkeypatch.setattr(worker_module, "read_worker_slice_memory", _fake_slice_memory)

    old_worker = AgentWorker(WorkerConfig(worker_root=worker_root, home=str(tmp_path / "old"), max_concurrency=2))
    old_worker._control_uid = os.stat(worker_root).st_uid
    old_worker._service_reservations()
    old_ack = read_reservation_ack(worker_root, request, allowed_uids={os.getuid()})
    assert old_ack is not None and old_ack["worker_epoch"] == old_worker._worker_epoch

    restarted = AgentWorker(WorkerConfig(worker_root=worker_root, home=str(tmp_path / "new"), max_concurrency=2))
    restarted._control_uid = os.stat(worker_root).st_uid
    assert restarted._reservation_for(task_dir) is None
    restarted._service_reservations()
    new_ack = read_reservation_ack(worker_root, request, allowed_uids={os.getuid()})
    assert new_ack is not None and new_ack["worker_epoch"] == restarted._worker_epoch
    assert restarted._reservation_for(task_dir) == request


@pytest.mark.parametrize("limit", [0, 4])
def test_worker_rejects_concurrency_outside_one_to_three(tmp_path, limit):
    with pytest.raises(ValueError, match="between 1 and 3"):
        WorkerConfig(worker_root=tmp_path, home=str(tmp_path / "home"), max_concurrency=limit)


@pytest.mark.parametrize("limit", [0, 4])
def test_core_settings_reject_concurrency_outside_worker_cap(tmp_path, limit):
    with pytest.raises(ConfigurationError, match="between 1 and 3"):
        Settings(data_dir=tmp_path, agent_max_concurrency=limit)


@pytest.mark.parametrize("limit", [1, 3])
def test_worker_loads_same_supervisor_concurrency_setting(monkeypatch, tmp_path, limit):
    monkeypatch.setenv("JARVIS_WORKER_ROOT", str(tmp_path / "worker"))
    monkeypatch.setenv("JARVIS_AGENT_MAX_CONCURRENCY", str(limit))

    assert WorkerConfig.from_env().max_concurrency == limit


def test_worker_concurrency_defaults_to_one(monkeypatch, tmp_path):
    monkeypatch.setenv("JARVIS_WORKER_ROOT", str(tmp_path / "worker"))
    monkeypatch.delenv("JARVIS_AGENT_MAX_CONCURRENCY", raising=False)

    assert WorkerConfig.from_env().max_concurrency == 1
