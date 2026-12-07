from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from jarvis_core.agents import antigravity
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


def _fake_antigravity(path: Path) -> Path:
    path.write_text(
        f"#!{sys.executable}\n"
        """import json, os, subprocess, sys, time
args = sys.argv[1:]
assert os.environ["AGY_CLI_DISABLE_AUTO_UPDATE"] == "true"
if args == ["--version"]:
    print("1.5.24")
    sys.exit(0)
if args == ["models"]:
    print("gemini-4-neon-medium   Gemini Neon (Medium)")
    sys.exit(0)
if args == ["usage", "--output-format", "text"]:
    assert os.environ["HOME"].endswith("agy-home")
    assert os.environ["TMPDIR"].endswith("/tmp")
    assert "GEMINI_API_KEY" not in os.environ
    print("\x1b[32mQuota:\x1b[0m")
    print("Gemini Models Weekly Limit Remaining 100% 2026-12-14 09:35 UTC")
    print("Gemini Models Five Hour Limit Remaining 100% 2026-12-07 14:35 UTC")
    print("Claude and GPT models Weekly Limit Remaining 50% 2026-12-09 10:04 UTC")
    print("Claude and GPT models Five Hour Limit Remaining 100% 1970-01-01 00:00 UTC")
    sys.exit(0)
assert args[:8] == ["--output-format", "stream-json", "--mode", "accept-edits", "--sandbox", "--settings", '{"useG1Credits":false}', "--model"]
assert os.environ["HOME"].endswith("agy-home")
assert "GEMINI_API_KEY" not in os.environ
model = args[8]
prompt = args[-1].splitlines()[-1]
if prompt == "no-auth":
    print("authentication required", file=sys.stderr)
    sys.exit(1)
print(json.dumps({"event":"init", "conversation_id":"agy-session","init":{"model":model}}), flush=True)
if prompt == "slow":
    time.sleep(5)
if prompt == "denied":
    print("tool requires approval", file=sys.stderr)
if prompt in {"tool-denied", "tool-denied-partial"}:
    print(json.dumps({"event":"step_update","step_update":{"step_type":"tool","state":"DONE",
          "tool_info":{"name":"run_command","output":"permission check failed: user denied permission -- DO NOT EXPOSE"}}}))
if prompt in {"worktree-edit", "tool-denied-partial", "stage-patch"}:
    with open("edited.txt", "w") as file:
        file.write("verified")
if prompt == "stage-patch":
    subprocess.run(["git", "add", "edited.txt"], check=True)
response = "" if prompt in {"empty-success", "worktree-edit", "unverified-success"} else "done"
print(json.dumps({"event":"result","result":{"status":"SUCCESS","response":response,"usage":{"input_tokens":3}}}), flush=True)
""",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


def test_mixed_antigravity_and_opencode_share_slots_and_cancel(tmp_path, monkeypatch):
    worker_root = tmp_path / "worker"
    (worker_root / "worktrees").mkdir(parents=True)
    agy = _fake_antigravity(tmp_path / "agy")
    settings = tmp_path / "agy-home/.gemini/antigravity-cli/settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text('{"useG1Credits":false}', encoding="utf-8")
    oc = _fake_opencode(tmp_path / "fake-opencode.py")
    common = 768 * 1024 * 1024
    first = _write_launch(worker_root, "agent_01", oc, seconds=4.5, reservation_bytes=common)
    mixed = _write_launch(worker_root, "agent_02", oc, reservation_bytes=common)
    next_task = _write_launch(worker_root, "agent_03", oc, reservation_bytes=common)
    for artifact, prompt in ((mixed, "slow"), (next_task, "ok")):
        path = artifact / "launch.json"
        spec = json.loads(path.read_text(encoding="utf-8"))
        task = {"model": "antigravity/gemini-4-neon-medium", "prompt": prompt}
        spec.update(task, executor="antigravity", provider="antigravity", subscription=None)
        spec["argv"] = antigravity.build_launch(str(agy), task, Path(spec["cwd"])).argv
        path.write_text(json.dumps(spec), encoding="utf-8")
    worker = AgentWorker(
        WorkerConfig(
            worker_root=worker_root,
            home=str(tmp_path / "opencode-home"),
            poll_seconds=0.01,
            heartbeat_seconds=1,
            cancel_grace_seconds=1,
            max_concurrency=2,
            reservation_control_uid=os.getuid(),
            antigravity_binary=str(agy),
            antigravity_home=settings.parents[2],
        )
    )
    monkeypatch.setenv("GEMINI_API_KEY", "fake-must-not-be-inherited")
    monkeypatch.setattr(
        worker,
        "_usage_limits",
        lambda binary, *_: (
            pytest.fail("Antigravity must not call OpenCode usage API")
            if binary == str(agy)
            else UsageLimitsObservation("test", "unavailable", None)
        ),
    )
    monkeypatch.setattr(worker, "_export_session", lambda *_args: False)
    monkeypatch.setattr(worker_module, "read_worker_slice_memory", _fake_slice_memory)
    monkeypatch.setattr(signal, "signal", lambda *_args: None)
    runner = threading.Thread(target=worker.run, daemon=True)
    runner.start()
    try:
        _wait_for(lambda: (first / "started.json").exists() and (mixed / "started.json").exists())
        assert not (next_task / "claimed").exists()
        (mixed / "cancel").write_text("cancelled\n", encoding="utf-8")
        _wait_for(lambda: (next_task / "status.json").exists())
        assert not (first / "status.json").exists()
        _wait_for(lambda: (first / "status.json").exists(), timeout=8)
        opened, cancelled, completed = (
            json.loads((artifact / "status.json").read_text(encoding="utf-8")) for artifact in (first, mixed, next_task)
        )
        assert [opened["state"], cancelled["state"], completed["state"]] == ["completed", "cancelled", "completed"]
        assert opened["worker_pid"] == cancelled["worker_pid"] == completed["worker_pid"]
        assert completed["actual_model"] == "antigravity/gemini-4-neon-medium"
        assert completed["actual_reasoning"] is None
        assert completed["session_id"] == "agy-session"
        assert completed["usage"]["input_tokens"] == 3
        assert completed["quota_before"]["status"] == completed["quota_after"]["status"] == "unknown"
        assert "provider_quota" not in opened
        for phase in ("before", "after"):
            sample = completed["provider_quota"][phase]
            assert sample["status"] == "observed"
            assert sample["source"] == "antigravity_cli_usage"
            assert sample["groups"]["claude_and_gpt"]["weekly"]["remaining_percent"] == 50
        started = json.loads((mixed / "started.json").read_text())
        assert started["provider_quota"]["before"]["status"] == "observed"
        assert started["provider_quota"]["after"] is None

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


@pytest.mark.parametrize(
    ("prompt", "expected"),
    [
        ("no-auth", "antigravity_authentication_required"),
        ("denied", "antigravity_permission_denied"),
        ("tool-denied", "antigravity_permission_denied"),
        ("tool-denied-partial", "antigravity_permission_denied_partial"),
        ("unverified-success", "antigravity_delivery_unverified"),
        ("trust-not-approved", "antigravity_workspace_untrusted"),
        ("empty-success", "antigravity_no_delivery"),
        ("worktree-edit", "exit_0"),
        ("slow", "timeout"),
        ("invalid-flag", "antigravity_invalid_invocation"),
        ("catalog-mismatch", "antigravity_model_unavailable"),
    ],
)
def test_antigravity_worker_preserves_honest_outcome(tmp_path, prompt, expected):
    worker_root = tmp_path / "worker"
    agy = _fake_antigravity(tmp_path / "agy")
    settings = tmp_path / "agy-home/.gemini/antigravity-cli/settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text('{"useG1Credits":false}', encoding="utf-8")
    oc = _fake_opencode(tmp_path / "fake-opencode.py")
    artifact = _write_launch(worker_root, "agent_fail", oc)
    path = artifact / "launch.json"
    spec = json.loads(path.read_text(encoding="utf-8"))
    model = "antigravity/gemini-4-neon-medium" if prompt != "catalog-mismatch" else "antigravity/unseen-model"
    task = {"model": model, "prompt": prompt}
    spec.update(task, executor="antigravity", provider="antigravity", subscription=None, timeout_seconds=1)
    spec["argv"] = antigravity.build_launch(str(agy), task, Path(spec["cwd"])).argv
    if prompt == "invalid-flag":
        spec["argv"].insert(1, "--dangerously-skip-permissions")
    if prompt in {"empty-success", "worktree-edit", "tool-denied-partial"}:
        _init_git_worktree(Path(spec["cwd"]))
        spec["timeout_seconds"] = 10
    worker = AgentWorker(
        WorkerConfig(
            worker_root=worker_root,
            home=str(tmp_path / "opencode-home"),
            poll_seconds=0.01,
            cancel_grace_seconds=1,
            antigravity_binary=str(agy),
            antigravity_home=settings.parents[2],
            antigravity_require_trusted_worktree=prompt == "trust-not-approved",
        )
    )
    assert worker._execute(spec, artifact)
    result = json.loads((artifact / "status.json").read_text(encoding="utf-8"))
    assert result["state"] == ("completed" if prompt == "worktree-edit" else "failed")
    assert result["stop_reason"] == expected
    assert result["quota_after"]["status"] == "unknown"
    if prompt in {"invalid-flag", "catalog-mismatch", "trust-not-approved"}:
        assert not (artifact / "started.json").exists()
    if prompt in {"empty-success", "tool-denied", "tool-denied-partial", "unverified-success"}:
        assert result["exit_code"] == 0
        assert result["session_id"] == "agy-session"
        assert "DO NOT EXPOSE" not in json.dumps(result)
    if prompt == "tool-denied-partial":
        assert result["provider_outcome"]["worktree"] == "changes_present"
        assert result["provider_outcome"]["diagnostic"] == "antigravity_permission_denied"
        assert (Path(spec["cwd"]) / "edited.txt").is_file()
    if prompt == "unverified-success":
        assert result["provider_outcome"]["worktree"] == "unknown"
        assert result["provider_outcome"]["response_present"] is False
    if prompt in {"empty-success", "worktree-edit"}:
        assert result["provider_outcome"]["response_present"] is False
        assert result["provider_outcome"]["worktree"] == (
            "changes_present" if prompt == "worktree-edit" else "no_changes"
        )


def _init_git_worktree(path: Path) -> None:
    for args in (
        ["init", "-q"],
        [
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "base",
        ],
    ):
        subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True)


@pytest.mark.parametrize("residual", [False, True])
def test_antigravity_pool_checks_exact_clean_checkout_and_release_identity(tmp_path, monkeypatch, residual):
    monkeypatch.setattr(worker_module.antigravity_containment, "exclusive_cgroup_empty", lambda: True)
    worker_root = tmp_path / "worker"
    agy = _fake_antigravity(tmp_path / "agy")
    settings = tmp_path / "agy-home/.gemini/antigravity-cli/settings.json"
    settings.parent.mkdir(parents=True)
    artifact = _write_launch(worker_root, "pooled", _fake_opencode(tmp_path / "opencode"))
    spec = json.loads((artifact / "launch.json").read_text())
    worktree = worker_root / "worktrees" / ".antigravity-slots" / "slot-1"
    worktree.parent.mkdir()
    Path(spec["cwd"]).rename(worktree)
    _init_git_worktree(worktree)
    exact_sha = subprocess.run(
        ["git", "-C", str(worktree), "rev-parse", "HEAD"], capture_output=True, check=True, text=True
    ).stdout.strip()
    task = {"model": "antigravity/gemini-4-neon-medium", "prompt": "worktree-edit"}
    spec.update(task, cwd=str(worktree), executor="antigravity", provider="antigravity")
    spec["argv"] = antigravity.build_launch(str(agy), task, worktree).argv
    worker = AgentWorker(
        WorkerConfig(
            worker_root=worker_root,
            home=str(tmp_path / "opencode-home"),
            antigravity_binary=str(agy),
            antigravity_home=settings.parents[2],
            antigravity_pool_enabled=True,
        ),
    )
    settings.write_text('{"useG1Credits":false}')
    spec["base_sha"] = exact_sha
    assert worker._execute(spec, artifact)
    status = artifact / "status.json"
    assert json.loads(status.read_text())["stop_reason"] == "antigravity_workspace_untrusted"
    assert not (artifact / "started.json").exists()
    settings.write_text(json.dumps({"useG1Credits": False, "trustedWorkspaces": [str(worktree)]}))

    spec["base_sha"] = "0" * 40
    assert worker._execute(spec, artifact)
    assert json.loads(status.read_text())["stop_reason"] == "antigravity_pool_checkout_unverified"
    assert not (artifact / "started.json").exists()

    if residual:
        monkeypatch.setattr(
            worker_module.antigravity_containment,
            "exclusive_cgroup_empty",
            lambda: not (worktree / "edited.txt").exists(),
        )
    spec["base_sha"] = exact_sha
    assert worker._execute(spec, artifact)
    result = json.loads(status.read_text())
    assert (worktree / "edited.txt").is_file()
    if residual:
        assert result["state"] == "failed"
        assert result["stop_reason"] == "antigravity_pool_cleanup_unverified"
        assert "pool_release" not in result
        return
    assert result["state"] == "completed"
    assert result["pool_release"] == {
        "proof": worker_module.antigravity_containment.PROOF,
        "task_id": spec["task_id"],
        "run_id": spec["run_id"],
        "workdir": str(worktree),
    }


def test_pilot_fails_closed_for_opencode_while_worker_containment_is_unknown(tmp_path, monkeypatch):
    cfg = {"worker_root": tmp_path, "home": str(tmp_path / "home"), "antigravity_pool_enabled": True}
    with pytest.raises(ValueError, match="exactly one"):
        WorkerConfig(**cfg, max_concurrency=2)
    worker = AgentWorker(WorkerConfig(**cfg))
    monkeypatch.setattr(worker_module.antigravity_containment, "exclusive_cgroup_empty", lambda: False)
    artifact = _write_launch(tmp_path, "opencode_no_overlap", _fake_opencode(tmp_path / "opencode"))
    spec = json.loads((artifact / "launch.json").read_text())
    assert worker._execute(spec, artifact)
    status = json.loads((artifact / "status.json").read_text())
    assert status["stop_reason"] == "worker_containment_unverified"
    assert not (artifact / "started.json").exists()
    assert "pool_release" not in status


@pytest.mark.parametrize(
    ("prompt", "checkout", "expects", "reason"),
    [
        ("ok", True, "auto", "exit_0"),
        ("ok", True, "response", "exit_0"),
        ("ok", True, "worktree_changes", "antigravity_expected_patch_missing"),
        ("ok", False, "worktree_changes", "antigravity_expected_patch_unverified"),
        ("worktree-edit", True, "worktree_changes", "antigravity_expected_patch_missing"),
        ("stage-patch", True, "worktree_changes", "exit_0"),
        ("worktree-edit", True, "response", "antigravity_expected_response_missing"),
    ],
)
def test_antigravity_stop_reason_respects_caller_expectation(tmp_path, prompt, checkout, expects, reason):
    worker_root = tmp_path / "worker"
    agy = _fake_antigravity(tmp_path / "agy")
    settings = tmp_path / "agy-home/.gemini/antigravity-cli/settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text('{"useG1Credits":false}', encoding="utf-8")
    artifact = _write_launch(worker_root, "expected_result", _fake_opencode(tmp_path / "unused"))
    spec = json.loads((artifact / "launch.json").read_text())
    cwd = Path(spec["cwd"])
    if checkout:
        _init_git_worktree(cwd)
    task = {"model": "antigravity/gemini-4-neon-medium", "prompt": prompt}
    spec.update(task, executor="antigravity", provider="antigravity", expected_result=expects)
    spec["argv"] = antigravity.build_launch(str(agy), task, cwd).argv
    worker = AgentWorker(
        WorkerConfig(
            worker_root=worker_root,
            home=str(tmp_path / "opencode-home"),
            antigravity_binary=str(agy),
            antigravity_home=settings.parents[2],
        ),
    )
    assert worker._execute(spec, artifact)
    outcome = json.loads((artifact / "status.json").read_text())
    assert outcome["exit_code"] == 0
    assert outcome["state"] == ("completed" if reason == "exit_0" else "failed")
    assert outcome["stop_reason"] == reason
    assert outcome["provider_quota"]["after"]["status"] == "observed"
