from __future__ import annotations

import asyncio
import grp
import json
import os
import pwd
import signal
import subprocess
import threading
from dataclasses import replace
from pathlib import Path

import httpx2
import jsonschema
import pytest
from conftest import (
    CallbackReceiver,
    FakeOpenCode,
    RunningSupervisor,
    agent_settings,
    make_git_project,
    subscribe_event,
    wait_for,
)
from mcp import Client

from jarvis_core.agents import worker as worker_module
from jarvis_core.agents.supervisor import AgentSupervisor
from jarvis_core.agents.util import request_fingerprint
from jarvis_core.agents.worker import AgentWorker, UsageLimitsObservation, WorkerConfig
from jarvis_core.agents.worker_memory import WorkerSliceMemory
from jarvis_core.agents.worker_protocol import atomic_write_json
from jarvis_core.events import get_event_definition
from jarvis_core.runtime import JarvisRuntime
from jarvis_core.timeutil import isoformat, utcnow


def validate_event(name: str, payload: dict) -> None:
    definition = get_event_definition(name)
    assert definition is not None
    jsonschema.Draft202012Validator(definition.payload_schema).validate(payload)


async def wait_status(service, task_id: str, statuses: set[str], timeout: float = 15):
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        try:
            view = service.status(task_id)
        except Exception:  # noqa: BLE001
            await asyncio.sleep(0.05)
            continue
        if view["status"] in statuses:
            return view
        await asyncio.sleep(0.05)
    raise AssertionError(f"task {task_id} did not reach {statuses}")


@pytest.fixture
def fake_opencode(tmp_path: Path) -> FakeOpenCode:
    return FakeOpenCode(tmp_path / "fake-bin")


@pytest.fixture
def project_root(tmp_path: Path) -> Path:
    root = tmp_path / "projects"
    make_git_project(root, "demo")
    return root


@pytest.fixture
def agent_cfg(settings, fake_opencode: FakeOpenCode, project_root: Path):
    return agent_settings(settings, fake_opencode, project_root)


@pytest.mark.asyncio
async def test_agent_task_completes_worktree_metrics_and_events(agent_cfg, fake_opencode: FakeOpenCode):
    fake_opencode.set_control(
        text="AGENT RESULT", input_tokens=11, output_tokens=7, reasoning_tokens=3, cost=0.02, sleep_seconds=0.25
    )
    runtime = JarvisRuntime(agent_cfg)
    await runtime.start()
    supervisor = AgentSupervisor(agent_cfg)
    supervisor_task = asyncio.create_task(supervisor.run())
    try:
        task = runtime.agents.start(
            project="demo",
            model="opencode/test-model",
            prompt="Implement the test change.",
            timeout_seconds=5,
            branch="jarvis/test-branch",
        )
        view = await wait_status(runtime.agents, task["task_id"], {"completed", "failed", "interrupted"})
        assert view["status"] == "completed", view
        assert view["session_id"] == "ses_fake_test"
        assert view["result_available"] is True
        assert view["metrics"]["usage"]["input_tokens"] == 11
        assert view["metrics"]["usage"]["output_tokens"] == 7
        assert view["metrics"]["usage"]["reasoning_tokens"] == 3
        assert view["metrics"]["usage"]["cost_usd"] == pytest.approx(0.02)
        assert view["metrics"]["resource_usage"]["ram_peak_bytes"] is not None
        assert view["exit_code"] == 0

        result = runtime.agents.result(task["task_id"])
        assert "AGENT RESULT" in result["result"]
        assert result["result_available"] is True
        assert result["artifacts"]

        row = runtime.db.fetchone("SELECT * FROM agent_tasks WHERE id=?", (task["task_id"],))
        workdir = Path(row["workdir"])
        assert workdir.is_dir()
        assert workdir.is_relative_to(agent_cfg.resolved_worktrees_root)
        branch = subprocess.run(
            ["git", "-C", str(workdir), "branch", "--show-current"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        assert branch == "jarvis/test-branch"

        events = {
            row["name"]
            for row in runtime.db.fetchall(
                "SELECT name FROM event_occurrences WHERE data_json LIKE ?", (f"%{task['task_id']}%",)
            )
        }
        assert "task.started" in events
        assert "task.completed" in events
    finally:
        supervisor._stop.set()
        await asyncio.wait_for(supervisor_task, timeout=15)
        await runtime.stop()


@pytest.mark.asyncio
async def test_isolated_worker_model_probe_is_unknown_when_only_control_was_checked(
    agent_cfg, fake_opencode: FakeOpenCode, tmp_path: Path
):
    cfg = replace(
        agent_cfg,
        worker_root=tmp_path / "worker",
        executor_user="jarvis-exec",
    )
    runtime = JarvisRuntime(cfg)
    await runtime.start()
    try:
        runtime.agents.repository.set_executor_state(
            name="opencode",
            version="fake-opencode",
            available=True,
            details={
                "available_models": [],
                "quota_snapshot": {
                    "workspace": {
                        "id": "raw-workspace-id",
                        "url": "https://private.invalid",
                        "token": "sup3r-secret-value",
                    }
                },
            },
        )
        model = runtime.agents.list_models()["models"][0]
        assert model["cli_available"] is None
        assert model["cli_availability"] == {
            "status": "unknown",
            "source": "worker_not_probed",
            "checked_at": runtime.agents.repository.get_executor_states()["opencode"]["checked_at"],
        }
        snapshot = runtime.agents.preflight(project="demo", model="opencode/test-model")
        assert snapshot["readiness"] == "unknown"
        assert snapshot["executor"]["available"] is None
        assert snapshot["model"]["catalog_available"] is None
        assert snapshot["model"]["scope"] == "worker"
        assert "route_available" not in snapshot["model"]
        assert snapshot["resources"]["observed_control_process"]["cgroup_scope"] == "control_process_cgroup"
        assert snapshot["resources"]["observed_control_process"]["disk"]["scope"] == "project_filesystem"
        assert snapshot["resources"]["worker_shared_budget"]["status"] == "unknown"
        executor = runtime.agents.list_executors()["executors"][0]
        assert executor["available"] is None
        assert executor["availability_status"] == "unknown"
        limits = runtime.agents.limits()
        assert limits["executor_available"] is None
        assert limits["resource_limits"]["verification"] == "declared_not_measured"
        assert limits["resource_limits"]["worker_shared_usage"]["status"] == "unknown"
        runtime_info = runtime.agents.runtime_info()
        rendered = json.dumps({"runtime_info": runtime_info, "preflight": snapshot})
        assert str(tmp_path) not in rendered
        assert "jarvis-exec" not in rendered
        assert "binary" not in rendered
        assert "workspace" not in rendered
        assert "limits" not in rendered
        assert "raw-workspace-id" not in rendered
        assert "https://private.invalid" not in rendered
        assert "sup3r-secret-value" not in rendered

        runtime.db.execute("UPDATE agent_executor_state SET checked_at='2000-01-01T00:00:00Z' WHERE name='opencode'")
        stale_snapshot = runtime.agents.preflight(project="demo", model="opencode/test-model")
        assert stale_snapshot["readiness"] == "not_ready"
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_preflight_reports_catalog_absence_without_claiming_route_failure(agent_cfg):
    runtime = JarvisRuntime(agent_cfg)
    await runtime.start()
    try:
        runtime.agents.repository.set_executor_state(
            name="opencode",
            version="fake-opencode",
            available=True,
            details={"available_models": []},
        )
        snapshot = runtime.agents.preflight(project="demo", model="opencode/test-model")
        assert snapshot["readiness"] == "not_ready"
        assert snapshot["model"]["catalog_available"] is False
        assert snapshot["model"]["scope"] == "control_process_cli_catalog"
        assert "route_available" not in snapshot["model"]
        invalid = runtime.agents.preflight(project="../not-a-project", model="opencode/test-model")
        disk = invalid["resources"]["observed_control_process"]["disk"]
        assert invalid["project"]["allowed"] is False
        assert disk["used_bytes"] is None
        assert disk["available_bytes"] is None
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_agent_limits_reports_worker_runtime_only_from_fresh_matching_identity(agent_cfg, tmp_path):
    worker_root = tmp_path / "worker-limits"
    worker_root.mkdir()
    cfg = replace(
        agent_cfg,
        worker_root=worker_root,
        executor_user=pwd.getpwuid(os.getuid()).pw_name,
        agent_max_concurrency=2,
        worker_heartbeat_stale_seconds=30,
    )
    runtime = JarvisRuntime(cfg)
    await runtime.start()
    try:
        assert runtime.agents.limits()["worker_runtime"]["status"] == "unknown"
        identity = {
            "worker_epoch": "epoch_" + ("a" * 32),
            "pid": os.getpid(),
            "heartbeat_at": isoformat(utcnow()),
            "max_concurrency": 2,
            "cpu_limit": 2,
            "memory_limit_mb": 2048,
        }
        atomic_write_json(worker_root / "worker-identity.json", identity, root=worker_root, mode=0o660)
        worker = runtime.agents.limits()["worker_runtime"]
        assert worker["status"] == "ready"
        assert worker["max_concurrency"] == 2
        assert worker["evidence"] == "worker_reported_configuration"
        assert worker["worker_shared_usage"]["status"] == "unknown"

        identity["heartbeat_at"] = "2000-01-01T00:00:00+00:00"
        atomic_write_json(worker_root / "worker-identity.json", identity, root=worker_root, mode=0o660)
        assert runtime.agents.limits()["worker_runtime"]["status"] == "stale"
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_mcp_limits_waits_for_worker_only_during_multislot_health_only(agent_cfg, monkeypatch):
    runtime = JarvisRuntime(replace(agent_cfg, agent_max_concurrency=2))
    await runtime.start()
    try:
        mode = "normal"
        calls = 0

        def report():
            nonlocal calls
            calls += 1
            status = "unknown" if calls == 1 else "ready"
            return {
                "resource_limits": {"max_concurrency": 2},
                "worker_runtime": {"status": status},
            }

        monkeypatch.setattr(runtime.agents, "limits", report)
        monkeypatch.setattr(runtime.maintenance, "status", lambda: {"mode": mode})

        normal = await runtime.agents.limits_for_mcp()
        assert normal["worker_runtime"]["status"] == "unknown"
        assert calls == 1

        mode = "health_only"
        calls = 0
        ready = await runtime.agents.limits_for_mcp()
        assert ready["worker_runtime"]["status"] == "ready"
        assert calls == 2
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_terminal_event_without_start_keeps_unknown_quota(agent_cfg):
    runtime = JarvisRuntime(agent_cfg)
    await runtime.start()
    try:
        task = runtime.agents.start(
            project="demo",
            model="opencode/test-model",
            prompt="Cancel before a supervisor claims this task.",
            timeout_seconds=5,
        )
        runtime.agents.cancel(task["task_id"])
        row = runtime.db.fetchone(
            "SELECT data_json FROM event_occurrences WHERE name='task.cancelled' AND data_json LIKE ?",
            (f"%{task['task_id']}%",),
        )
        assert row is not None
        payload = json.loads(row["data_json"])
        validate_event("task.cancelled", payload)
        assert payload["started_at"] is None
        assert payload["quota"]["before"]["status"] == "not_applicable"
        assert payload["quota"]["before"]["measured_at"] is None
        assert payload["quota"]["after"]["status"] == "not_applicable"
        assert payload["quota"]["before"]["windows"]["rolling_5h"]["percent"] is None
        assert payload["quota"]["attribution"]["personal"] is False
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_malformed_quota_snapshot_does_not_block_terminal_event(agent_cfg):
    from dataclasses import replace

    cfg = replace(agent_cfg, opencode_allowed_models=("opencode-go/test-model",))
    runtime = JarvisRuntime(cfg)
    await runtime.start()
    try:
        task = runtime.agents.start(
            project="demo",
            model="opencode-go/test-model",
            prompt="Publish even when worker quota data is malformed.",
            timeout_seconds=5,
        )
        claimed = runtime.agents.repository.claim_next()
        assert claimed is not None
        finished = runtime.agents.repository.finish(
            task["task_id"],
            status="failed",
            finished_at="2026-12-04T12:01:00.000Z",
            exit_code=1,
            stop_reason="exit_nonzero",
            result_available=False,
            result_summary=None,
            metrics={
                "quota_before": {
                    "status": {"invalid": True},
                    "windows": {"rolling_5h": {"status": ["observed"], "percent_semantics": []}},
                },
                "quota_after": {
                    "status": ["unknown"],
                    "windows": {"rolling_5h": {"status": {}, "limited": "false"}},
                },
            },
        )

        assert runtime.agents.publisher.emit_terminal(finished) is True
        row = runtime.db.fetchone(
            "SELECT data_json FROM event_occurrences WHERE name='task.failed' AND data_json LIKE ?",
            (f"%{task['task_id']}%",),
        )
        assert row is not None
        payload = json.loads(row["data_json"])
        assert payload["quota"]["before"]["status"] == "not_measured"
        assert payload["quota"]["after"]["status"] == "unknown"
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_legacy_raw_go_limits_are_not_published_as_free_quota(agent_cfg, tmp_path: Path):
    runtime = JarvisRuntime(agent_cfg)
    await runtime.start()
    supervisor = AgentSupervisor(agent_cfg)
    supervisor.db.open()
    try:
        task = runtime.agents.start(
            project="demo",
            model="opencode/test-model",
            prompt="Publish only legacy raw quota evidence matching this Free task.",
            timeout_seconds=5,
        )
        row = runtime.agents.repository.claim_next()
        assert row is not None
        task_dir = tmp_path / "legacy-raw-quota"
        task_dir.mkdir()
        raw_go_limits = {
            "go": {
                "rolling": {"percent": 10, "limited": False, "resetsAt": 1796398614000},
                "weekly": {"percent": 20, "limited": True, "resetsAt": 1796398614000},
                "monthly": {"percent": 30, "limited": False, "resetsAt": 1796398614000},
            }
        }

        await supervisor._finalize_worker(
            row,
            {
                "task_dir": str(task_dir),
                "stdout_path": str(task_dir / "stdout.log"),
                "stderr_path": str(task_dir / "stderr.log"),
            },
            {
                "state": "completed",
                "stop_reason": "exit_0",
                "started_at": "2026-12-04T12:00:00.000Z",
                "finished_at": "2026-12-04T12:01:00.000Z",
                "limits_before": raw_go_limits,
                "limits_after": raw_go_limits,
            },
        )

        result = runtime.agents.result(task["task_id"])
        assert result["metrics"]["limits_before"] == raw_go_limits
        assert result["metrics"]["quota_before"]["status"] == "not_applicable"
        assert result["metrics"]["quota_after"]["status"] == "not_applicable"
        row = runtime.db.fetchone(
            "SELECT data_json FROM event_occurrences WHERE name='task.completed' AND data_json LIKE ?",
            (f"%{task['task_id']}%",),
        )
        assert row is not None
        payload = json.loads(row["data_json"])
        assert payload["provider"] == "opencode"
        assert payload["subscription"] == "OpenCode Personal"
        assert payload["quota"]["before"]["status"] == "not_applicable"
        assert payload["quota"]["after"]["status"] == "not_applicable"
        assert payload["quota"]["before"]["windows"]["rolling_5h"]["percent"] is None
        assert payload["quota"]["after"]["windows"]["rolling_5h"]["limited"] is None
    finally:
        supervisor.db.close()
        await runtime.stop()


@pytest.mark.asyncio
async def test_never_started_worker_failure_does_not_emit_started(agent_cfg, tmp_path: Path):
    runtime = JarvisRuntime(agent_cfg)
    await runtime.start()
    supervisor = AgentSupervisor(agent_cfg)
    supervisor.db.open()
    try:
        task = runtime.agents.start(
            project="demo",
            model="opencode/test-model",
            prompt="A provider process that cannot launch must not be marked started.",
            timeout_seconds=5,
        )
        row = runtime.agents.repository.claim_next()
        assert row is not None
        task_dir = tmp_path / "never-started"
        task_dir.mkdir()
        await supervisor._finalize_worker(
            row,
            {
                "task_dir": str(task_dir),
                "stdout_path": str(task_dir / "stdout.log"),
                "stderr_path": str(task_dir / "stderr.log"),
            },
            {
                "state": "failed",
                "stop_reason": "worker_error",
                "started_at": None,
                "finished_at": "2026-12-04T12:01:00.000Z",
                "error": "process launch failed",
            },
        )

        assert (
            runtime.db.scalar(
                "SELECT COUNT(*) FROM event_occurrences WHERE name='task.started' AND data_json LIKE ?",
                (f"%{task['task_id']}%",),
            )
            == 0
        )
        assert (
            runtime.db.scalar(
                "SELECT COUNT(*) FROM event_occurrences WHERE name='task.failed' AND data_json LIKE ?",
                (f"%{task['task_id']}%",),
            )
            == 1
        )
    finally:
        supervisor.db.close()
        await runtime.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["opencode/test-model", "opencode-go/test-model"])
async def test_fast_worker_status_emits_started_with_persisted_before_quota(agent_cfg, tmp_path: Path, model: str):
    from jarvis_core.agents.quota import snapshot_from_limits

    agent_cfg = replace(agent_cfg, opencode_allowed_models=(model,))
    runtime = JarvisRuntime(agent_cfg)
    await runtime.start()
    supervisor = AgentSupervisor(agent_cfg)
    supervisor.db.open()
    try:
        runtime.agents.start(
            project="demo",
            model=model,
            prompt="Finish before the supervisor observes started.json.",
            timeout_seconds=5,
        )
        task = runtime.agents.repository.claim_next()
        assert task is not None
        task_dir = tmp_path / "fast-task"
        task_dir.mkdir()
        raw = {
            "go": {
                "rolling": {"percent": 10, "limited": False, "resetsAt": 1796398614000},
                "weekly": {"percent": 20, "limited": False, "resetsAt": 1796398614000},
                "monthly": {"percent": 30, "limited": False, "resetsAt": 1796398614000},
            }
        }
        status = {
            "state": "completed",
            "stop_reason": "exit_0",
            "exit_code": 0,
            "started_at": "2026-12-04T12:00:00.000Z",
            "finished_at": "2026-12-04T12:01:00.000Z",
            "quota_before": snapshot_from_limits(
                raw,
                provider="opencode-go",
                subscription="OpenCode Go",
                measured_at="2026-12-04T12:00:00.000Z",
            ),
            "quota_after": snapshot_from_limits(
                raw,
                provider="opencode-go",
                subscription="OpenCode Go",
                measured_at="2026-12-04T12:01:00.000Z",
            ),
        }
        spec = {
            "task_dir": str(task_dir),
            "stdout_path": str(task_dir / "stdout.log"),
            "stderr_path": str(task_dir / "stderr.log"),
        }
        await supervisor._finalize_worker(task, spec, status)
        started = runtime.db.fetchone(
            "SELECT data_json FROM event_occurrences WHERE name='task.started' AND data_json LIKE ?",
            (f"%{task['id']}%",),
        )
        assert started is not None
        payload = json.loads(started["data_json"])
        validate_event("task.started", payload)
        assert payload["started_at"] == status["started_at"]
        go = model.startswith("opencode-go/")
        assert payload["quota"]["before"]["status"] == ("observed" if go else "not_applicable")
        before_rolling = payload["quota"]["before"]["windows"]["rolling_5h"]
        assert before_rolling["percent"] == (10 if go else None)
        assert before_rolling["used_percent"] == (10 if go else None)
        assert before_rolling["remaining_percent"] == (90 if go else None)
        assert before_rolling["measured_at"] == (status["started_at"] if go else None)
        assert payload["quota"]["after"] is None
        assert runtime.db.scalar("SELECT COUNT(*) FROM event_occurrences WHERE name='task.started'") == 1
        completed = runtime.db.fetchone(
            "SELECT data_json FROM event_occurrences WHERE name='task.completed' AND data_json LIKE ?",
            (f"%{task['id']}%",),
        )
        assert completed is not None
        terminal = json.loads(completed["data_json"])
        validate_event("task.completed", terminal)
        assert terminal["quota"]["after"]["windows"]["weekly"]["remaining_percent"] == (80 if go else None)
        assert terminal["quota"]["attribution"]["personal"] is False
    finally:
        supervisor.db.close()
        await runtime.stop()


@pytest.mark.asyncio
async def test_agent_timeout_is_persisted_and_process_is_gone(agent_cfg, fake_opencode: FakeOpenCode):
    fake_opencode.set_control(text="SHOULD NOT FINISH", sleep_seconds=30)
    runtime = JarvisRuntime(agent_cfg)
    await runtime.start()
    supervisor = AgentSupervisor(agent_cfg)
    supervisor_task = asyncio.create_task(supervisor.run())
    try:
        task = runtime.agents.start(
            project="demo",
            model="opencode/test-model",
            prompt="Sleep forever.",
            timeout_seconds=1,
        )
        view = await wait_status(runtime.agents, task["task_id"], {"failed"}, timeout=20)
        assert view["stop_reason"] == "timeout"
        assert view["exit_code"] not in (0, None)
        row = runtime.db.fetchone("SELECT pid FROM agent_tasks WHERE id=?", (task["task_id"],))
        assert row["pid"]
        assert not Path(f"/proc/{row['pid']}").exists()
        failed_events = runtime.db.fetchall(
            "SELECT data_json FROM event_occurrences WHERE name='task.failed' AND data_json LIKE ?",
            (f"%{task['task_id']}%",),
        )
        assert len(failed_events) == 1
        payload = json.loads(failed_events[0]["data_json"])
        validate_event("task.failed", payload)
        assert payload["stop_reason"] == "timeout"
        assert payload["status"] == "failed"
        assert payload["quota"]["before"]["status"] == "not_applicable"
        assert payload["quota"]["after"]["status"] == "not_applicable"
        assert payload["quota"]["before"]["windows"]["rolling_5h"]["percent"] is None
        assert payload["quota"]["attribution"]["personal"] is False
    finally:
        supervisor._stop.set()
        await asyncio.wait_for(supervisor_task, timeout=15)
        await runtime.stop()


@pytest.mark.asyncio
async def test_cancel_marks_cancelled_and_kills_process_tree(agent_cfg, fake_opencode: FakeOpenCode):
    fake_opencode.set_control(text="SHOULD NOT FINISH", sleep_seconds=30, child=True)
    runtime = JarvisRuntime(agent_cfg)
    await runtime.start()
    supervisor = AgentSupervisor(agent_cfg)
    supervisor_task = asyncio.create_task(supervisor.run())
    try:
        task = runtime.agents.start(
            project="demo",
            model="opencode/test-model",
            prompt="Spawn a child and wait.",
            timeout_seconds=30,
        )
        await wait_status(runtime.agents, task["task_id"], {"running"})
        row = runtime.db.fetchone("SELECT workdir FROM agent_tasks WHERE id=?", (task["task_id"],))
        child_file = Path(row["workdir"]) / ".fake-child.pid"
        deadline = asyncio.get_running_loop().time() + 10
        while not child_file.exists() and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.05)
        child_pid = int(child_file.read_text())
        assert Path(f"/proc/{child_pid}").exists()
        runtime.agents.cancel(task["task_id"])
        view = await wait_status(runtime.agents, task["task_id"], {"cancelled"}, timeout=20)
        assert view["stop_reason"] == "cancelled"
        await asyncio.sleep(0.3)
        assert not Path(f"/proc/{child_pid}").exists()
        cancelled_events = runtime.db.fetchall(
            "SELECT data_json FROM event_occurrences WHERE name='task.cancelled' AND data_json LIKE ?",
            (f"%{task['task_id']}%",),
        )
        assert len(cancelled_events) == 1
        cancelled_payload = json.loads(cancelled_events[0]["data_json"])
        validate_event("task.cancelled", cancelled_payload)
        assert cancelled_payload["stop_reason"] == "cancelled"
    finally:
        supervisor._stop.set()
        await asyncio.wait_for(supervisor_task, timeout=15)
        await runtime.stop()


@pytest.mark.asyncio
async def test_subprocess_supervisor_delivers_native_completion_webhook(
    agent_cfg, fake_opencode: FakeOpenCode, server_factory
):
    fake_opencode.set_control(text="SUBPROCESS RESULT")
    receiver = CallbackReceiver()
    supervisor = RunningSupervisor(agent_cfg)
    try:
        server = server_factory(agent_cfg)
        supervisor.start()
        await wait_for(lambda: (agent_cfg.data_dir / "supervisor.lock").exists() or None, timeout=10)
        await asyncio.sleep(0.5)
        async with httpx2.AsyncClient() as http:
            response = await subscribe_event(http, server.url, receiver.url, request_id=1)
            assert response.status_code == 200, response.text
            started_sub = await subscribe_event(http, server.url, receiver.url, name="task.started", request_id=2)
            assert started_sub.status_code == 200, started_sub.text
        async with Client(server.url) as client:
            task = (
                await client.call_tool(
                    "start_agent_task",
                    {
                        "project": "demo",
                        "model": "opencode/test-model",
                        "prompt": "Return a result.",
                        "timeout_seconds": 10,
                    },
                )
            ).structured_content
        assert task["status"] == "queued"

        def matching_events():
            events = [event for event in receiver.events if event["payload"]["data"].get("task_id") == task["task_id"]]
            names = {event["payload"]["name"] for event in events}
            return events if names >= {"task.started", "task.completed"} else None

        delivered_events = await wait_for(matching_events, timeout=20)
        delivered = next(event for event in delivered_events if event["payload"]["name"] == "task.completed")
        payload = delivered["payload"]
        assert payload["name"] == "task.completed"
        assert payload["data"]["task_id"] == task["task_id"]
        assert payload["data"]["executor"] == "opencode"
        assert payload["data"]["model"] == "opencode/test-model"
        assert delivered["signature_valid"] is True
        names = {event["payload"]["name"] for event in delivered_events}
        assert {"task.started", "task.completed"} <= names
        async with Client(server.url) as client:
            result = (await client.call_tool("get_agent_task_result", {"task_id": task["task_id"]})).structured_content
        assert result["result_available"] is True
        assert "SUBPROCESS RESULT" in result["result"]
    finally:
        supervisor.stop()
        receiver.close()


@pytest.mark.asyncio
async def test_supervisor_crash_recovery_marks_interrupted_without_retry(agent_cfg, fake_opencode: FakeOpenCode):
    fake_opencode.set_control(text="CRASH", sleep_seconds=30, child=True)
    runtime = JarvisRuntime(agent_cfg)
    await runtime.start()
    supervisor = RunningSupervisor(agent_cfg)
    restarted = None
    try:
        supervisor.start()
        await asyncio.sleep(0.5)
        task = runtime.agents.start(
            project="demo",
            model="opencode/test-model",
            prompt="Wait for crash recovery.",
            timeout_seconds=30,
        )
        await wait_status(runtime.agents, task["task_id"], {"running"})
        row = runtime.db.fetchone("SELECT workdir, pgid FROM agent_tasks WHERE id=?", (task["task_id"],))
        child_file = Path(row["workdir"]) / ".fake-child.pid"
        deadline = asyncio.get_running_loop().time() + 10
        while not child_file.exists() and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.05)
        child_pid = int(child_file.read_text())
        supervisor.crash_supervisor_only()
        await asyncio.sleep(0.2)
        assert Path(f"/proc/{child_pid}").exists()

        restarted = RunningSupervisor(agent_cfg)
        restarted.start()
        view = await wait_status(runtime.agents, task["task_id"], {"interrupted"}, timeout=20)
        assert view["stop_reason"] == "supervisor_restart"
        assert view["attempts"] == 1
        await asyncio.sleep(0.5)
        assert not Path(f"/proc/{child_pid}").exists()
        terminal_events = runtime.db.scalar(
            "SELECT COUNT(*) FROM event_occurrences WHERE name='task.interrupted' AND data_json LIKE ?",
            (f"%{task['task_id']}%",),
        )
        assert terminal_events == 1
        interrupted = runtime.db.fetchone(
            "SELECT data_json FROM event_occurrences WHERE name='task.interrupted' AND data_json LIKE ?",
            (f"%{task['task_id']}%",),
        )
        validate_event("task.interrupted", json.loads(interrupted["data_json"]))
    finally:
        if restarted is not None:
            restarted.stop()
        supervisor.stop()
        await runtime.stop()


@pytest.mark.asyncio
async def test_start_idempotency_and_separate_provider_limits(agent_cfg):
    from dataclasses import replace

    from jarvis_core.errors import AgentTaskConflict

    cfg = replace(
        agent_cfg,
        opencode_allowed_models=("opencode/test-model", "opencode-go/other-model"),
    )
    runtime = JarvisRuntime(cfg)
    await runtime.start()
    try:
        first = runtime.agents.start(
            project="demo",
            model="opencode/test-model",
            prompt="idempotent task",
            task_id="agent_fixed",
        )
        assert first["created"] is True
        second = runtime.agents.start(
            project="demo",
            model="opencode/test-model",
            prompt="idempotent task",
            task_id="agent_fixed",
        )
        assert second["created"] is False
        assert second["run_id"] == first["run_id"]
        assert runtime.db.scalar("SELECT COUNT(*) FROM agent_tasks") == 1
        with pytest.raises(AgentTaskConflict):
            runtime.agents.start(
                project="demo",
                model="opencode/test-model",
                prompt="different task",
                task_id="agent_fixed",
            )
        models = runtime.agents.list_models()
        assert {entry["id"] for entry in models["models"]} == {"opencode/test-model", "opencode-go/other-model"}
        limits = runtime.agents.limits()
        providers = {entry["provider"]: entry for entry in limits["providers"]}
        assert set(providers) == {"opencode", "opencode-go"}
        assert providers["opencode"]["models"] == ["opencode/test-model"]
        assert providers["opencode-go"]["models"] == ["opencode-go/other-model"]
        assert limits["resource_limits"]["max_concurrency"] == 1
        assert limits["active_tasks"] == 1
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_agent_limits_reuses_worker_quota_timestamp_and_source(agent_cfg):
    from jarvis_core.agents.quota import snapshot_from_limits

    cfg = replace(agent_cfg, opencode_allowed_models=("opencode-go/test-model",))
    runtime = JarvisRuntime(cfg)
    await runtime.start()
    try:
        task = runtime.agents.start(
            project="demo",
            model="opencode-go/test-model",
            prompt="Expose the worker quota timestamp in the read-only limits summary.",
            timeout_seconds=5,
        )
        claimed = runtime.agents.repository.claim_next()
        assert claimed is not None
        raw_before = {"go": {"rolling": {"percent": 10, "limited": False, "resetsAt": 1796398614000}}}
        raw_after = {"go": {"rolling": {"percent": 15, "limited": False, "resetsAt": 1796398614000}}}
        before_at = "2026-12-04T12:00:00.000Z"
        after_at = isoformat(utcnow())
        runtime.agents.repository.finish(
            task["task_id"],
            status="completed",
            started_at=before_at,
            finished_at=after_at,
            exit_code=0,
            stop_reason="exit_0",
            result_available=True,
            result_summary="done",
            metrics={
                "limits_before": raw_before,
                "limits_after": raw_after,
                "quota_before": snapshot_from_limits(
                    raw_before,
                    provider="opencode-go",
                    subscription="OpenCode Go",
                    measured_at=before_at,
                ),
                "quota_after": snapshot_from_limits(
                    raw_after,
                    provider="opencode-go",
                    subscription="OpenCode Go",
                    measured_at=after_at,
                ),
            },
        )

        limits = runtime.agents.limits()
        provider = next(entry for entry in limits["providers"] if entry["provider"] == "opencode-go")
        assert provider["latest_observed"] == raw_after
        normalized = provider["latest_quota"]
        assert normalized["windows"]["rolling_5h"]["used_percent"] == 15
        assert normalized["windows"]["rolling_5h"]["remaining_percent"] == 85
        assert normalized["windows"]["rolling_5h"]["measured_at"] == after_at
        assert normalized["attribution"]["personal"] is False
        assert provider["measured_at"] == after_at
        assert provider["source"] == "opencode_usage_limits"
        assert provider["freshness"] == "fresh"

        result = runtime.agents.result(task["task_id"])
        assert result["metrics"]["limits_after"] == raw_after
        assert result["metrics"]["quota_after"]["measured_at"] == after_at
        assert result["metrics"]["quota_after"]["source"] == "opencode_usage_limits"
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_agent_limits_marks_historical_quota_stale_or_unknown(agent_cfg):
    from jarvis_core.agents.quota import snapshot_from_limits

    cfg = replace(agent_cfg, opencode_allowed_models=("opencode-go/test-model",))
    runtime = JarvisRuntime(cfg)
    await runtime.start()
    try:
        historical = runtime.agents.start(
            project="demo",
            model="opencode-go/test-model",
            prompt="Read an older quota observation.",
            timeout_seconds=5,
        )
        assert runtime.agents.repository.claim_next() is not None
        raw = {"go": {"rolling": {"percent": 10, "limited": False, "resetsAt": 1796398614000}}}
        historical_at = "2026-12-04T12:00:00.000Z"
        runtime.agents.repository.finish(
            historical["task_id"],
            status="completed",
            started_at=historical_at,
            finished_at=historical_at,
            exit_code=0,
            stop_reason="exit_0",
            result_available=True,
            result_summary="old",
            metrics={
                "limits_after": raw,
                "quota_after": snapshot_from_limits(
                    raw,
                    provider="opencode-go",
                    subscription="OpenCode Go",
                    measured_at=historical_at,
                ),
            },
        )

        provider = next(entry for entry in runtime.agents.limits()["providers"] if entry["provider"] == "opencode-go")
        assert provider["latest_observed"] == raw
        assert provider["measured_at"] == historical_at
        assert provider["source"] == "opencode_usage_limits"
        assert provider["freshness"] == "stale"

        latest = runtime.agents.start(
            project="demo",
            model="opencode-go/test-model",
            prompt="Read the newest raw quota observation without a worker timestamp.",
            timeout_seconds=5,
        )
        assert runtime.agents.repository.claim_next() is not None
        raw_latest = {"go": {"rolling": {"percent": 25, "limited": False, "resetsAt": 1796398614000}}}
        runtime.agents.repository.finish(
            latest["task_id"],
            status="completed",
            started_at="2026-12-05T12:00:00.000Z",
            finished_at="2026-12-05T12:00:00.000Z",
            exit_code=0,
            stop_reason="exit_0",
            result_available=True,
            result_summary="latest",
            metrics={"limits_after": raw_latest},
        )

        provider = next(entry for entry in runtime.agents.limits()["providers"] if entry["provider"] == "opencode-go")
        assert provider["latest_observed"] == raw_latest
        assert provider["latest_quota"]["windows"]["rolling_5h"]["remaining_percent"] == 75
        assert provider["latest_quota"]["windows"]["rolling_5h"]["measured_at"] is None
        assert provider["measured_at"] is None
        assert provider["source"] is None
        assert provider["freshness"] == "unknown"
        result = runtime.agents.result(latest["task_id"])
        assert result["metrics"]["limits_after"] == raw_latest
        assert result["metrics"].get("quota_after") is None
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_parallel_tasks_complete_without_event_loss(
    agent_cfg, fake_opencode: FakeOpenCode, tmp_path, monkeypatch
):
    worker_root = tmp_path / "worker"
    cfg = replace(
        agent_cfg,
        agent_max_concurrency=2,
        worker_root=worker_root,
        executor_user=pwd.getpwuid(os.getuid()).pw_name,
        executor_group=grp.getgrgid(os.getgid()).gr_name,
        supervisor_poll_seconds=0.02,
        worker_poll_seconds=0.02,
        worker_start_timeout_seconds=10,
        worker_heartbeat_stale_seconds=30,
    )
    observed_memory = WorkerSliceMemory(300 * 1024 * 1024, 2 * 1024 * 1024 * 1024)
    monkeypatch.setattr(worker_module, "read_worker_slice_memory", lambda: observed_memory)
    monkeypatch.setattr(signal, "signal", lambda *_args: None)
    release_file = tmp_path / "release-parallel"
    fake_opencode.set_control(text="PARALLEL OK", release_file=str(release_file))
    worker = AgentWorker(
        WorkerConfig(
            worker_root=worker_root,
            home=str(worker_root / "home"),
            poll_seconds=0.02,
            heartbeat_seconds=1,
            cancel_grace_seconds=1,
            max_concurrency=2,
            reservation_control_uid=os.getuid(),
        )
    )
    monkeypatch.setattr(worker, "_usage_limits", lambda *_args: UsageLimitsObservation("fixture", "unavailable", None))
    monkeypatch.setattr(worker, "_export_session", lambda *_args: False)
    real_headroom = worker._has_memory_headroom
    deferred = threading.Event()

    def defer_once(request):
        if request["task_id"] == "parallel-second" and not deferred.is_set():
            deferred.set()
            return False
        return real_headroom(request)

    monkeypatch.setattr(worker, "_has_memory_headroom", defer_once)
    worker_thread = threading.Thread(target=worker.run, daemon=True)
    worker_thread.start()
    runtime = JarvisRuntime(cfg)
    await runtime.start()
    supervisor = AgentSupervisor(cfg)

    async def no_git_sync_socket():
        # This test uses verified local HEAD, not project-sync RPC.
        return None

    monkeypatch.setattr(supervisor, "_start_git_sync_server", no_git_sync_socket)
    supervisor_task = asyncio.create_task(supervisor.run())
    try:
        project = cfg.resolved_projects_root / "demo"
        base_sha = subprocess.check_output(["git", "-C", str(project), "rev-parse", "HEAD"], text=True).strip()

        def start(task_id):
            return runtime.agents.start(
                project="demo",
                model="opencode/test-model",
                prompt=task_id,
                task_id=task_id,
                expected_base_sha=base_sha,
                timeout_seconds=10,
            )

        first = start("parallel-first")
        await wait_status(runtime.agents, first["task_id"], {"running"}, timeout=10)
        # The second task returns to the queue before spawn while the first is demonstrably active.
        # It must re-validate and use its clean worktree without spending another attempt.
        second = start("parallel-second")
        await wait_status(runtime.agents, second["task_id"], {"running"}, timeout=10)
        assert deferred.is_set()
        rows = [runtime.agents.repository.get(task["task_id"]) for task in (first, second)]
        assert all(row["status"] == "running" and row["attempts"] == 1 for row in rows)
        worktrees = [Path(row["workdir"]) for row in rows]
        assert len(set(worktrees)) == 2
        for worktree in worktrees:
            assert (
                subprocess.check_output(["git", "-C", str(worktree), "rev-parse", "HEAD"], text=True).strip()
                == base_sha
            )
        release_file.touch()
        await wait_status(runtime.agents, first["task_id"], {"completed"}, timeout=20)
        await wait_status(runtime.agents, second["task_id"], {"completed"}, timeout=20)
        for task in (first, second):
            count = runtime.db.scalar(
                "SELECT COUNT(*) FROM event_occurrences WHERE name='task.completed' AND data_json LIKE ?",
                (f"%{task['task_id']}%",),
            )
            assert count == 1
    finally:
        release_file.touch()
        supervisor._stop.set()
        await asyncio.wait_for(supervisor_task, timeout=20)
        await runtime.stop()
        worker._stop.set()
        worker_thread.join(timeout=5)
    assert not worker_thread.is_alive()


@pytest.mark.asyncio
async def test_maintenance_timeout_does_not_interrupt_running_agent_and_drains(agent_cfg, fake_opencode: FakeOpenCode):
    started_file = fake_opencode.root / "maintenance-fake-started"
    release_file = fake_opencode.root / "maintenance-fake-release"
    fake_opencode.set_control(
        text="finish after drain",
        started_file=str(started_file),
        release_file=str(release_file),
    )
    runtime = JarvisRuntime(agent_cfg)
    await runtime.start()
    supervisor = AgentSupervisor(agent_cfg)
    supervisor_task = asyncio.create_task(supervisor.run())
    try:
        task = runtime.agents.start(
            project="demo", model="opencode/test-model", prompt="finish without interruption", timeout_seconds=30
        )
        await wait_status(runtime.agents, task["task_id"], {"running"})
        await wait_for(started_file.is_file)
        timed_out = await runtime.begin_maintenance(0.02)
        assert timed_out["mode"] == "draining"
        assert timed_out["state"] == "drain_timeout"
        assert runtime.agents.status(task["task_id"])["status"] in {"starting", "running"}

        release_file.touch()
        await wait_status(runtime.agents, task["task_id"], {"completed"}, timeout=20)
        completed = await runtime.begin_maintenance(5)
        assert completed["mode"] == "health_only"
        assert completed["active_tasks"] == 0
    finally:
        release_file.touch()
        supervisor._stop.set()
        await asyncio.gather(supervisor_task, return_exceptions=True)
        await runtime.stop()


@pytest.mark.asyncio
async def test_graceful_sigterm_marks_interrupted(agent_cfg, fake_opencode: FakeOpenCode):
    fake_opencode.set_control(text="TERM", sleep_seconds=30)
    runtime = JarvisRuntime(agent_cfg)
    await runtime.start()
    supervisor = RunningSupervisor(agent_cfg)
    try:
        supervisor.start()
        await asyncio.sleep(0.5)
        task = runtime.agents.start(
            project="demo",
            model="opencode/test-model",
            prompt="Wait for SIGTERM.",
            timeout_seconds=30,
        )
        await wait_status(runtime.agents, task["task_id"], {"running"})
        supervisor.stop()
        view = await wait_status(runtime.agents, task["task_id"], {"interrupted"}, timeout=20)
        assert view["stop_reason"] == "supervisor_shutdown"
    finally:
        supervisor.stop()
        await runtime.stop()


@pytest.mark.asyncio
async def test_isolated_worker_spool_completes_without_control_access(agent_cfg, fake_opencode: FakeOpenCode, tmp_path):
    from dataclasses import replace

    from conftest import RunningWorker

    worker_root = tmp_path / "worker"
    project_root = worker_root / "projects"
    make_git_project(project_root, "demo")
    cfg = replace(
        agent_cfg,
        worker_root=worker_root,
        executor_user="jarvis-exec",
        executor_group="jarvis-worker",
        projects_root=project_root,
        worktrees_root=worker_root / "worktrees",
        artifacts_root=worker_root / "tasks",
    )
    fake_opencode.set_control(
        text="ISOLATED WORKER RESULT",
        sleep_seconds=0.2,
        limits_before={
            "workspace": {
                "id": "raw-workspace-id",
                "name": "Private Workspace",
                "url": "https://private.invalid/workspace",
                "token": "sup3r-secret-token",
            },
            "go": {
                "rolling": {"percent": 10, "limited": False, "resetsAt": 1796398614000},
                "weekly": {"percent": 20, "limited": False, "resetsAt": 1796398614000},
                "monthly": {"percent": 30, "limited": False, "resetsAt": 1796398614000},
            },
            "budgets": [{"secret": "do-not-publish"}],
        },
        limits_after={
            "workspace": {"id": "raw-workspace-id"},
            "go": {
                "rolling": {"percent": 15, "limited": True, "resetsAt": 1796398614000},
                "weekly": {"percent": 25, "limited": False, "resetsAt": 1796398614000},
                "monthly": {"percent": 35, "limited": False, "resetsAt": 1796398614000},
            },
        },
    )
    worker = RunningWorker(cfg)
    runtime = JarvisRuntime(cfg)
    await runtime.start()
    supervisor = AgentSupervisor(cfg)
    supervisor_task = asyncio.create_task(supervisor.run())
    try:
        worker.start()
        await asyncio.sleep(0.3)
        task = runtime.agents.start(
            project="demo",
            model="opencode/test-model",
            prompt="Return a result from the isolated worker.",
            timeout_seconds=15,
        )
        view = await wait_status(runtime.agents, task["task_id"], {"completed", "failed", "interrupted"}, timeout=30)
        assert view["status"] == "completed", view
        result = runtime.agents.result(task["task_id"])
        assert "ISOLATED WORKER RESULT" in result["result"]
        assert result["metrics"]["limits_before"]["go"]["rolling"]["percent"] == 10
        assert result["metrics"]["limits_after"]["go"]["rolling"]["percent"] == 15
        assert result["metrics"]["quota_before"]["status"] == "not_applicable"
        assert result["metrics"]["quota_after"]["status"] == "not_applicable"
        assert result["metrics"]["quota_before"]["windows"]["rolling_5h"]["percent"] is None
        assert result["metrics"]["quota_after"]["windows"]["rolling_5h"]["percent"] is None

        started = await wait_for(
            lambda: runtime.db.fetchone(
                "SELECT data_json FROM event_occurrences WHERE name='task.started' AND data_json LIKE ?",
                (f"%{task['task_id']}%",),
            ),
            timeout=10,
        )
        started_payload = json.loads(started["data_json"])
        validate_event("task.started", started_payload)
        assert started_payload["quota"]["before"]["status"] == "not_applicable"
        assert started_payload["quota"]["before"]["windows"]["rolling_5h"]["percent"] is None
        assert started_payload["quota"]["after"] is None
        assert started_payload["quota"]["attribution"]["personal"] is False

        completed = await wait_for(
            lambda: runtime.db.fetchone(
                "SELECT data_json FROM event_occurrences WHERE name='task.completed' AND data_json LIKE ?",
                (f"%{task['task_id']}%",),
            ),
            timeout=10,
        )
        completed_payload = json.loads(completed["data_json"])
        validate_event("task.completed", completed_payload)
        assert completed_payload["quota"]["before"]["status"] == "not_applicable"
        assert completed_payload["quota"]["after"]["status"] == "not_applicable"
        assert completed_payload["quota"]["before"]["windows"]["rolling_5h"]["percent"] is None
        assert completed_payload["quota"]["after"]["windows"]["rolling_5h"]["percent"] is None
        assert completed_payload["quota"]["attribution"]["personal"] is False
        rendered_events = json.dumps([started_payload, completed_payload])
        assert "raw-workspace-id" not in rendered_events
        assert "Private Workspace" not in rendered_events
        assert "https://private.invalid" not in rendered_events
        assert "sup3r-secret-token" not in rendered_events
        assert "do-not-publish" not in rendered_events
        limits = runtime.agents.limits()
        assert limits["isolation"]["mode"] == "separate-worker"
        assert limits["providers"][0]["latest_observed"]["go"]["rolling"]["percent"] == 15
        spec = json.loads((Path(cfg.resolved_artifacts_root) / task["task_id"] / "launch.json").read_text())
        assert "JARVIS_DB_PATH" not in json.dumps(spec)
        assert "JARVIS_OAUTH_PASSWORD_HASH" not in json.dumps(spec)
        assert str(cfg.database_path) not in json.dumps(spec)
        assert Path(spec["cwd"]).is_relative_to(worker_root)
    finally:
        supervisor._stop.set()
        await asyncio.wait_for(supervisor_task, timeout=20)
        worker.stop()
        await runtime.stop()


def test_worker_protocol_rejects_paths_outside_worker_root(tmp_path):
    from jarvis_core.agents.worker_protocol import WorkerProtocolError, validate_spec_paths

    root = tmp_path / "worker"
    task_dir = root / "tasks" / "agent_1"
    task_dir.mkdir(parents=True)
    spec = {
        "task_dir": str(task_dir),
        "cwd": str(tmp_path),
        "stdout_path": str(task_dir / "stdout.log"),
        "stderr_path": str(task_dir / "stderr.log"),
        "session_export_path": str(task_dir / "session.json"),
        "cancel_path": str(task_dir / "cancel"),
        "heartbeat_path": str(task_dir / "heartbeat"),
        "started_path": str(task_dir / "started.json"),
        "status_path": str(task_dir / "status.json"),
        "argv": ["/bin/true"],
        "timeout_seconds": 10,
    }
    try:
        validate_spec_paths(spec, root)
    except WorkerProtocolError as exc:
        assert "cwd escapes" in str(exc)
    else:
        raise AssertionError("worker accepted a work directory outside its root")


def test_worker_env_example_has_no_control_secrets():
    root = Path(__file__).resolve().parents[1]
    text = (root / "deploy" / "systemd" / "jarvis-worker.env.example").read_text()
    assert "JARVIS_DATA_DIR" not in text
    assert "JARVIS_OAUTH_PASSWORD_HASH" not in text
    assert "JARVIS_DB_PATH" not in text
    assert "JARVIS_WORKER_ROOT" in text


@pytest.mark.asyncio
async def test_mcp_task_uses_verified_base_sha_without_touching_main(
    settings, fake_opencode: FakeOpenCode, project_root: Path, server_factory
):
    project = project_root / "demo"
    base_sha = subprocess.run(
        ["git", "-C", str(project), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    subprocess.run(["git", "-C", str(project), "branch", "selected/base", base_sha], check=True)
    (project / "README.md").write_text("# changed on main\n")
    subprocess.run(["git", "-C", str(project), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(project), "commit", "-qm", "main advances"], check=True)
    main_sha = subprocess.run(
        ["git", "-C", str(project), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    assert main_sha != base_sha

    cfg = agent_settings(settings, fake_opencode, project_root)
    runs_file = settings.data_dir.parent / "fake-opencode-runs.txt"
    fake_opencode.set_control(run_count_file=str(runs_file))
    runtime = JarvisRuntime(cfg)
    await runtime.start()
    supervisor = AgentSupervisor(cfg)
    supervisor_task = asyncio.create_task(supervisor.run())
    server = server_factory(cfg)
    try:
        async with Client(server.url) as client:
            rejected = await client.call_tool(
                "start_agent_task",
                {
                    "project": "demo",
                    "model": "opencode/test-model",
                    "prompt": "This must not be queued.",
                    "expected_base_sha": "not-a-sha",
                },
            )
            assert rejected.is_error
            assert "full hexadecimal commit SHA" in rejected.content[0].text
            invalid_branch = await client.call_tool(
                "start_agent_task",
                {
                    "project": "demo",
                    "model": "opencode/test-model",
                    "prompt": "This must not be queued.",
                    "branch": "../DEV",
                },
            )
            assert invalid_branch.is_error
            assert "safe git ref" in invalid_branch.content[0].text
            mismatch = await client.call_tool(
                "start_agent_task",
                {
                    "project": "demo",
                    "model": "opencode/test-model",
                    "prompt": "This must not be queued.",
                    "base_ref": "selected/base",
                    "expected_base_sha": "0" * 40,
                },
            )
            assert mismatch.is_error
            assert "base ref mismatch" in mismatch.content[0].text

            legacy_args = {
                "project": "demo",
                "executor": "opencode",
                "model": "opencode/test-model",
                "reasoning": None,
                "prompt": "Legacy v4 task.",
                "timeout_seconds": 5,
                "branch": None,
                "worktree": None,
            }
            legacy_id = "legacy-v4-pending"
            runtime.agents.repository.create(
                task_id=legacy_id,
                run_id="run_legacy_v4_pending",
                request_hash=request_fingerprint(legacy_args),
                project="demo",
                project_path=str(project),
                executor="opencode",
                provider="opencode",
                model="opencode/test-model",
                reasoning=None,
                subscription="OpenCode Personal",
                prompt="Legacy v4 task.",
                timeout_seconds=5,
                branch=None,
                worktree=None,
            )
            legacy_retry = await client.call_tool(
                "start_agent_task",
                {
                    "project": "demo",
                    "model": "opencode/test-model",
                    "prompt": "Legacy v4 task.",
                    "timeout_seconds": 5,
                    "task_id": legacy_id,
                },
            )
            assert legacy_retry.is_error is False, legacy_retry.content
            assert legacy_retry.structured_content["idempotent"] is True
            assert legacy_retry.structured_content["base_sha"] in {None, main_sha}

            args = {
                "project": "demo",
                "model": "opencode/test-model",
                "prompt": "Return a short result.",
                "task_id": "verified-base",
                "base_ref": "selected/base",
                "expected_base_sha": base_sha,
                "timeout_seconds": 5,
            }
            first_response = await client.call_tool("start_agent_task", args)
            assert first_response.is_error is False, first_response.content
            task = first_response.structured_content
            subprocess.run(
                ["git", "-C", str(project), "branch", "-f", "selected/base", main_sha],
                check=True,
                capture_output=True,
            )
            replay_response = await client.call_tool("start_agent_task", args)
            assert replay_response.is_error is False, replay_response.content
            replay = replay_response.structured_content
            assert replay["task_id"] == task["task_id"]
            assert replay["idempotent"] is True
            assert task["base_sha"] == base_sha
            assert task["base_ref"] == "selected/base"
            status = None
            deadline = asyncio.get_running_loop().time() + 15
            while asyncio.get_running_loop().time() < deadline:
                status = (
                    await client.call_tool("get_agent_task_status", {"task_id": task["task_id"]})
                ).structured_content
                if status["status"] in {"completed", "failed", "interrupted"}:
                    break
                await asyncio.sleep(0.05)
            assert status is not None and status["status"] == "completed", status
            assert status["base_sha"] == base_sha
            assert status["branch"] == "jarvis/verified-base"
            row = runtime.db.fetchone("SELECT workdir FROM agent_tasks WHERE id=?", (task["task_id"],))
            workdir = Path(row["workdir"])
            actual_worktree_sha = subprocess.run(
                ["git", "-C", str(workdir), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
            ).stdout.strip()
            assert actual_worktree_sha == base_sha
            legacy_status = None
            legacy_deadline = asyncio.get_running_loop().time() + 15
            while asyncio.get_running_loop().time() < legacy_deadline:
                legacy_status = (
                    await client.call_tool("get_agent_task_status", {"task_id": legacy_id})
                ).structured_content
                if legacy_status["status"] in {"completed", "failed", "interrupted"}:
                    break
                await asyncio.sleep(0.05)
            assert legacy_status is not None and legacy_status["status"] == "completed", legacy_status
            assert legacy_status["base_ref"] == "HEAD"
            assert legacy_status["base_sha"] == main_sha
            assert runs_file.read_text().splitlines() == ["run", "run"]
            assert (
                subprocess.run(
                    ["git", "-C", str(project), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
                ).stdout.strip()
                == main_sha
            )
            bad_ref = await client.call_tool(
                "start_agent_task",
                {
                    "project": "demo",
                    "model": "opencode/test-model",
                    "prompt": "Must fail before queueing.",
                    "base_ref": "does-not-exist",
                },
            )
            assert bad_ref.is_error
            assert "does not resolve to a commit" in bad_ref.content[0].text
    finally:
        server.stop()
        supervisor._stop.set()
        await asyncio.wait_for(supervisor_task, timeout=15)
        await runtime.stop()


def _git(path: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(path), *args], capture_output=True, text=True, check=True, timeout=10
    ).stdout.strip()


@pytest.mark.asyncio
async def test_mcp_sync_and_remote_task_fetch_exact_branch_without_touching_dirty_clone(
    settings, fake_opencode: FakeOpenCode, project_root: Path, server_factory
):
    remote = settings.data_dir.parent / "demo.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    project = project_root / "demo"
    _git(project, "branch", "-M", "DEV")
    _git(project, "remote", "add", "origin", str(remote))
    _git(project, "push", "-u", "origin", "DEV")
    subprocess.run(["git", "--git-dir", str(remote), "symbolic-ref", "HEAD", "refs/heads/DEV"], check=True)
    old_sha = _git(project, "rev-parse", "HEAD")

    publisher = settings.data_dir.parent / "publisher"
    subprocess.run(["git", "clone", "-q", str(remote), str(publisher)], check=True)
    _git(publisher, "config", "user.email", "test@example.invalid")
    _git(publisher, "config", "user.name", "Test")
    (publisher / "README.md").write_text("# remote advance\n")
    _git(publisher, "add", "README.md")
    _git(publisher, "commit", "-qm", "remote advance")
    _git(publisher, "push", "origin", "DEV")
    _git(publisher, "tag", "release-fixture")
    _git(publisher, "push", "origin", "refs/tags/release-fixture")
    remote_sha = _git(publisher, "rev-parse", "HEAD")
    assert remote_sha != old_sha

    # This tracked local edit must survive fetch and must never be checked out.
    (project / "README.md").write_text("# local dirty content\n")
    from jarvis_core.agents.git_sync import ProjectGitSync

    git_paths = [project / ".git", *(project / ".git").rglob("*")]
    original_modes = {path: path.stat().st_mode & 0o777 for path in git_paths}
    try:
        for path in sorted(git_paths, key=lambda item: len(item.parts)):
            path.chmod(0o555 if path.is_dir() else 0o444)
        denied = ProjectGitSync().sync(project, "DEV")
        assert denied["result"] == "failed"
        assert denied["reason"] in {"fetch_rejected", "fetch_unavailable"}
        assert _git(project, "rev-parse", "refs/remotes/origin/DEV") == old_sha
    finally:
        for path, mode in sorted(original_modes.items(), key=lambda item: len(item[0].parts), reverse=True):
            path.chmod(mode)
    cfg = agent_settings(settings, fake_opencode, project_root)
    run_count_file = settings.data_dir.parent / "remote-sync-opencode-runs.txt"
    fake_opencode.set_control(text="remote base accepted", sleep_seconds=0.05, run_count_file=str(run_count_file))
    runtime = JarvisRuntime(cfg)
    await runtime.start()
    supervisor = RunningSupervisor(cfg)
    supervisor.start()
    await wait_for(lambda: (cfg.data_dir / "agent-git-sync.sock").is_socket())
    server = server_factory(cfg)
    try:
        async with Client(server.url) as client:
            info = await client.call_tool("get_server_info", {})
            assert "sync_project" in info.structured_content["capabilities"]["tools"]
            sync_capability = info.structured_content["execution"]["agent_runtime"]["project_sync"]
            assert sync_capability == {
                "tool": "sync_project",
                "supported": True,
                "transport": "supervisor_unix_socket",
                "timeout_seconds": 75,
            }
            wrong_sha = await client.call_tool(
                "start_agent_task",
                {
                    "project": "demo",
                    "model": "opencode/test-model",
                    "prompt": "Must fail after fetching the requested branch.",
                    "task_id": "remote-sha-mismatch",
                    "base_ref": "refs/remotes/origin/DEV",
                    "expected_base_sha": "0" * 40,
                },
            )
            assert wrong_sha.is_error
            assert "base ref mismatch" in wrong_sha.content[0].text
            assert "before_sha=" in wrong_sha.content[0].text
            assert f"after_sha={remote_sha}" in wrong_sha.content[0].text
            assert runtime.agents.repository.get_if_exists("remote-sha-mismatch") is None

            synced = await client.call_tool("sync_project", {"project": "demo", "branch": "DEV"})
            assert synced.is_error is False, synced.content
            evidence = synced.structured_content
            assert evidence == {
                "project": "demo",
                "branch": "DEV",
                "before_sha": remote_sha,
                "after_sha": remote_sha,
                "result": "synced",
                "reason": None,
            }
            assert _git(project, "rev-parse", "HEAD") == old_sha
            tag_ref = subprocess.run(
                ["git", "-C", str(project), "show-ref", "--verify", "--quiet", "refs/tags/release-fixture"],
                check=False,
            )
            assert tag_ref.returncode == 1
            assert (project / "README.md").read_text() == "# local dirty content\n"

            outside = await client.call_tool("sync_project", {"project": "../outside", "branch": "DEV"})
            assert outside.is_error
            invalid = await client.call_tool("sync_project", {"project": "demo", "branch": "--upload-pack=x"})
            assert invalid.is_error

            started = await client.call_tool(
                "start_agent_task",
                {
                    "project": "demo",
                    "model": "opencode/test-model",
                    "prompt": "Use the verified remote SHA.",
                    "task_id": "remote-sha-accepted",
                    "branch": "jarvis/remote-sha-accepted",
                    "base_ref": "refs/remotes/origin/DEV",
                    "expected_base_sha": remote_sha,
                },
            )
            assert started.is_error is False, started.content
            task = started.structured_content
            assert task["base_ref"] == "refs/remotes/origin/DEV"
            assert task["base_sha"] == remote_sha
            assert task["git_sync"] == {
                "before_sha": remote_sha,
                "after_sha": remote_sha,
                "result": "synced",
                "reason": None,
            }
            status = await wait_status(runtime.agents, task["task_id"], {"completed", "failed", "interrupted"})
            assert status["status"] == "completed", status
            assert status["base_sha"] == remote_sha
            workdir = Path(
                runtime.db.fetchone("SELECT workdir FROM agent_tasks WHERE id=?", (task["task_id"],))["workdir"]
            )
            assert _git(workdir, "rev-parse", "HEAD") == remote_sha
            assert _git(project, "rev-parse", "HEAD") == old_sha
            assert (project / "README.md").read_text() == "# local dirty content\n"
            assert run_count_file.read_text().splitlines() == ["run"]

            # A remote rewind is rejected without moving the confirmed tracking ref.
            _git(publisher, "reset", "--hard", old_sha)
            _git(publisher, "push", "--force", "origin", "DEV")
            rewound = await client.call_tool("sync_project", {"project": "demo", "branch": "DEV"})
            assert rewound.is_error is False
            assert rewound.structured_content["result"] == "failed"
            assert rewound.structured_content["reason"] == "non_fast_forward"
            assert rewound.structured_content["before_sha"] == remote_sha
            assert rewound.structured_content["after_sha"] == remote_sha
            assert _git(project, "rev-parse", "refs/remotes/origin/DEV") == remote_sha
    finally:
        server.stop()
        supervisor.stop()
        await runtime.stop()


@pytest.mark.asyncio
async def test_mcp_sync_project_is_blocked_by_maintenance_and_does_not_fetch(
    settings, fake_opencode: FakeOpenCode, project_root: Path, server_factory
):
    remote = settings.data_dir.parent / "maintenance.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    project = project_root / "demo"
    _git(project, "branch", "-M", "DEV")
    _git(project, "remote", "add", "origin", str(remote))
    _git(project, "push", "-u", "origin", "DEV")
    subprocess.run(["git", "--git-dir", str(remote), "symbolic-ref", "HEAD", "refs/heads/DEV"], check=True)
    project_sha = _git(project, "rev-parse", "HEAD")
    publisher = settings.data_dir.parent / "maintenance-publisher"
    subprocess.run(["git", "clone", "-q", str(remote), str(publisher)], check=True)
    _git(publisher, "config", "user.email", "test@example.invalid")
    _git(publisher, "config", "user.name", "Test")
    (publisher / "next.txt").write_text("next\n")
    _git(publisher, "add", "next.txt")
    _git(publisher, "commit", "-qm", "advance")
    _git(publisher, "push", "origin", "DEV")

    cfg = agent_settings(settings, fake_opencode, project_root)
    runtime = JarvisRuntime(cfg)
    await runtime.start()
    server = server_factory(cfg)
    try:
        async with Client(server.url) as client:
            unavailable = await client.call_tool("sync_project", {"project": "demo", "branch": "DEV"})
            assert unavailable.is_error
            assert "supervisor is unavailable" in unavailable.content[0].text
            not_queued = await client.call_tool(
                "start_agent_task",
                {
                    "project": "demo",
                    "model": "opencode/test-model",
                    "prompt": "Supervisor absence must not queue work.",
                    "task_id": "missing-supervisor-sync",
                    "remote_branch": "DEV",
                },
            )
            assert not_queued.is_error
            assert runtime.agents.repository.get_if_exists("missing-supervisor-sync") is None
        runtime.maintenance.begin_drain()
        async with Client(server.url) as client:
            result = await client.call_tool("sync_project", {"project": "demo", "branch": "DEV"})
            assert result.is_error
            task = await client.call_tool(
                "start_agent_task",
                {
                    "project": "demo",
                    "model": "opencode/test-model",
                    "prompt": "Must be blocked before fetch or model start.",
                    "task_id": "maintenance-blocked-fetch",
                    "remote_branch": "DEV",
                },
            )
            assert task.is_error
            assert "maintenance" in task.content[0].text.lower()
            # The prior tracking ref remains at the initial SHA: no fetch was admitted.
            assert _git(project, "rev-parse", "refs/remotes/origin/DEV") == project_sha
    finally:
        server.stop()
        await runtime.stop()


@pytest.mark.asyncio
async def test_mcp_parallel_sync_requests_are_serialized_per_project(
    settings, fake_opencode: FakeOpenCode, project_root: Path, server_factory, monkeypatch
):
    import threading
    import time

    from jarvis_core.agents.git_sync import ProjectGitSync

    remote = settings.data_dir.parent / "parallel.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    project = project_root / "demo"
    _git(project, "branch", "-M", "DEV")
    _git(project, "remote", "add", "origin", str(remote))
    _git(project, "push", "-u", "origin", "DEV")
    subprocess.run(["git", "--git-dir", str(remote), "symbolic-ref", "HEAD", "refs/heads/DEV"], check=True)

    state_lock = threading.Lock()
    state = {"active": 0, "maximum": 0}
    original_sync = ProjectGitSync.sync

    def observed_sync(self, project_path, branch):
        with state_lock:
            state["active"] += 1
            state["maximum"] = max(state["maximum"], state["active"])
        try:
            time.sleep(0.05)
            return original_sync(self, project_path, branch)
        finally:
            with state_lock:
                state["active"] -= 1

    monkeypatch.setattr(ProjectGitSync, "sync", observed_sync)
    cfg = agent_settings(settings, fake_opencode, project_root)
    runtime = JarvisRuntime(cfg)
    await runtime.start()
    supervisor = AgentSupervisor(cfg)
    supervisor_task = asyncio.create_task(supervisor.run())
    server = server_factory(cfg)
    try:
        async with Client(server.url) as client:
            results = await asyncio.gather(
                client.call_tool("sync_project", {"project": "demo", "branch": "DEV"}),
                client.call_tool(
                    "start_agent_task",
                    {
                        "project": "demo",
                        "model": "opencode/test-model",
                        "prompt": "Queue from the exact remote branch.",
                        "task_id": "parallel-remote-start",
                        "remote_branch": "DEV",
                    },
                ),
            )
            missing = await client.call_tool("sync_project", {"project": "demo", "branch": "not-on-origin"})
        assert all(not result.is_error for result in results), [result.content for result in results]
        assert results[1].structured_content["base_sha"] == _git(project, "rev-parse", "refs/remotes/origin/DEV")
        assert state["maximum"] == 1
        assert missing.is_error is False
        assert missing.structured_content["result"] == "failed"
        assert missing.structured_content["reason"] == "fetch_rejected"
    finally:
        server.stop()
        supervisor._stop.set()
        await asyncio.wait_for(supervisor_task, timeout=15)
        await runtime.stop()


def test_git_sync_preserves_trusted_ssh_identity_and_rejects_arbitrary_commands(
    project_root: Path, tmp_path: Path, monkeypatch
):
    from jarvis_core.agents.git_sync import ProjectGitSync

    remote = tmp_path / "ssh-config.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    project = project_root / "demo"
    _git(project, "branch", "-M", "DEV")
    _git(project, "remote", "add", "origin", str(remote))
    _git(project, "push", "-u", "origin", "DEV")
    subprocess.run(["git", "--git-dir", str(remote), "symbolic-ref", "HEAD", "refs/heads/DEV"], check=True)

    # Preserve the configured identity only after strict argv validation.
    marker = tmp_path / "untrusted-command-ran"
    _git(
        project,
        "config",
        "core.sshCommand",
        "ssh -i /var/lib/jarvis-core/home/.ssh/id_ed25519 "
        "-F /etc/ssh/ssh_config -o UserKnownHostsFile=/etc/ssh/known_hosts -o BatchMode=no",
    )
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)
    monkeypatch.delenv("GIT_SSH_COMMAND", raising=False)

    original_run = ProjectGitSync._run
    fetch_envs: list[str] = []

    def observe_fetch(project_path, args, **kwargs):
        if args and args[0] == "fetch":
            fetch_envs.append(kwargs["env"]["GIT_SSH_COMMAND"])
        return original_run(project_path, args, **kwargs)

    monkeypatch.setattr(ProjectGitSync, "_run", staticmethod(observe_fetch))
    result = ProjectGitSync().sync(project, "DEV")
    assert result["result"] == "synced", result
    assert fetch_envs == [
        "ssh -oBatchMode=yes -i /var/lib/jarvis-core/home/.ssh/id_ed25519 "
        "-F /etc/ssh/ssh_config -o UserKnownHostsFile=/etc/ssh/known_hosts"
    ]
    assert not marker.exists()

    # A service-level GIT_SSH_COMMAND takes precedence and preserves its
    # allowlisted identity arguments.
    monkeypatch.setenv(
        "GIT_SSH_COMMAND",
        "ssh -i /trusted/runtime_key -o UserKnownHostsFile=/trusted/known_hosts",
    )
    second = ProjectGitSync().sync(project, "DEV")
    assert second["result"] == "synced", second
    assert fetch_envs[-1] == ("ssh -oBatchMode=yes -i /trusted/runtime_key -o UserKnownHostsFile=/trusted/known_hosts")

    # Shell wrappers and command-executing OpenSSH options from repository
    # config fail closed; they are never passed to Git or logged.
    monkeypatch.delenv("GIT_SSH_COMMAND")
    fetch_count = len(fetch_envs)
    for untrusted in (f"sh -c touch {marker}", f"ssh -oProxyCommand=touch\\ {marker}"):
        _git(project, "config", "core.sshCommand", untrusted)
        rejected = ProjectGitSync().sync(project, "DEV")
        assert rejected == {
            "before_sha": result["after_sha"],
            "after_sha": result["after_sha"],
            "result": "failed",
            "reason": "ssh_configuration_invalid",
        }
        assert len(fetch_envs) == fetch_count
    assert not marker.exists()


def test_git_sync_reports_post_fetch_failure_and_cleans_temporary_ref(project_root: Path, tmp_path: Path, monkeypatch):
    from jarvis_core.agents.git_sync import ProjectGitSync

    remote = tmp_path / "post-fetch.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    project = project_root / "demo"
    _git(project, "branch", "-M", "DEV")
    _git(project, "remote", "add", "origin", str(remote))
    _git(project, "push", "-u", "origin", "DEV")
    subprocess.run(["git", "--git-dir", str(remote), "symbolic-ref", "HEAD", "refs/heads/DEV"], check=True)
    before_sha = _git(project, "rev-parse", "HEAD")

    publisher = tmp_path / "post-fetch-publisher"
    subprocess.run(["git", "clone", "-q", str(remote), str(publisher)], check=True)
    _git(publisher, "config", "user.email", "test@example.invalid")
    _git(publisher, "config", "user.name", "Test")
    (publisher / "next.txt").write_text("fetched commit\n")
    _git(publisher, "add", "next.txt")
    _git(publisher, "commit", "-qm", "advance after fetch")
    _git(publisher, "push", "origin", "DEV")
    candidate_sha = _git(publisher, "rev-parse", "HEAD")

    original_run = ProjectGitSync._run
    observed = {"fetch_completed": False}

    def fail_ancestry(project_path, args, **kwargs):
        if "fetch" in args:
            observed["fetch_completed"] = True
        if args[0] == "merge-base":
            raise subprocess.TimeoutExpired("git merge-base", 5)
        return original_run(project_path, args, **kwargs)

    monkeypatch.setattr(ProjectGitSync, "_run", staticmethod(fail_ancestry))
    result = ProjectGitSync().sync(project, "DEV")
    assert observed["fetch_completed"] is True
    assert result == {
        "before_sha": before_sha,
        "after_sha": before_sha,
        "result": "failed",
        "reason": "ancestry_check_failed",
    }
    assert _git(project, "for-each-ref", "--format=%(refname)", "refs/jarvis-sync") == ""
    assert (
        subprocess.run(
            ["git", "-C", str(project), "cat-file", "-e", f"{candidate_sha}^{{commit}}"], check=False
        ).returncode
        == 0
    )


def test_project_sync_lock_has_optional_bounded_wait(tmp_path: Path):
    from jarvis_core.agents.git_sync import project_sync_lock
    from jarvis_core.errors import AgentValidationError

    root = tmp_path / "sync-locks"
    with (
        project_sync_lock(root, "demo"),
        pytest.raises(AgentValidationError, match="project sync is busy"),
        project_sync_lock(root, "demo", timeout_seconds=0.01),
    ):
        raise AssertionError("contended lock unexpectedly acquired")


def test_project_sync_client_rejects_untrusted_supervisor_before_sending(tmp_path: Path, monkeypatch):
    import os
    import struct

    from jarvis_core.agents import git_sync_ipc
    from jarvis_core.errors import AgentValidationError

    class FakeSocket:
        sent = False

        def __init__(self, *_args):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def settimeout(self, _timeout):
            pass

        def connect(self, _path):
            pass

        def getsockopt(self, _level, _option, _length):
            return struct.pack("3i", 123, os.getuid() + 1, os.getgid())

        def sendall(self, _payload):
            type(self).sent = True

    monkeypatch.setattr(git_sync_ipc.socket, "socket", FakeSocket)
    with pytest.raises(AgentValidationError, match="identity is not trusted"):
        git_sync_ipc.request_sync(tmp_path, "demo", "DEV")
    assert FakeSocket.sent is False


@pytest.mark.asyncio
async def test_git_sync_shutdown_does_not_unlink_replaced_socket(agent_cfg, tmp_path: Path):
    import socket

    path = tmp_path / "agent-git-sync.sock"
    replacement_path = tmp_path / "replacement.sock"
    previous = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    previous.bind(str(path))
    identity = path.lstat()
    replacement = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    replacement.bind(str(replacement_path))
    path.unlink()
    replacement_path.rename(path)
    replacement_identity = path.lstat()
    assert (replacement_identity.st_dev, replacement_identity.st_ino) != (identity.st_dev, identity.st_ino)
    previous.close()

    supervisor = AgentSupervisor(agent_cfg)
    supervisor._git_sync_socket = path
    supervisor._git_sync_socket_identity = (identity.st_dev, identity.st_ino)
    try:
        await supervisor._stop_git_sync_server()
        assert path.is_socket()
    finally:
        replacement.close()
        path.unlink()


@pytest.mark.asyncio
async def test_antigravity_worker_outcome_round_trips_to_mcp_and_terminal_event(agent_cfg, tmp_path):
    supervisor = AgentSupervisor(agent_cfg)
    runtime = JarvisRuntime(agent_cfg)
    supervisor.db.open()
    runtime.db.open()
    try:
        task, _ = supervisor.repository.create(
            task_id="agy_outcome_test",
            run_id="run_outcome_test",
            request_hash="test",
            project="demo",
            project_path=str(tmp_path),
            executor="antigravity",
            provider="antigravity",
            model="antigravity/gemini-4-neon-medium",
            reasoning="medium",
            subscription=None,
            prompt="A synthetic supervisor boundary test.",
            timeout_seconds=30,
            branch=None,
            worktree=None,
        )
        expected = {
            "worktree": "changes_present",
            "response_present": False,
            "diagnostic": "antigravity_permission_denied",
        }
        stop_reason = "antigravity_permission_denied_partial"
        await supervisor._finalize_worker(
            task,
            {
                "task_dir": str(tmp_path),
                "stdout_path": str(tmp_path / "stdout"),
                "stderr_path": str(tmp_path / "stderr"),
            },
            {
                "state": "failed",
                "exit_code": 0,
                "stop_reason": stop_reason,
                "provider_outcome": {**expected, "untrusted_raw_data": "sensitive-canary"},
            },
        )
        task_id = task["id"]
        assert runtime.agents.status(task_id)["metrics"]["provider_outcome"] == expected
        assert runtime.agents.result(task_id)["metrics"]["provider_outcome"] == expected
        row = runtime.db.fetchone(
            "SELECT data_json FROM event_occurrences WHERE name='task.failed' AND data_json LIKE ?", (f"%{task_id}%",)
        )
        assert row is not None
        payload = json.loads(row["data_json"])
        validate_event("task.failed", payload)
        assert payload["stop_reason"] == stop_reason
        assert payload["provider_outcome"] == expected
        assert "sensitive-canary" not in row["data_json"]
    finally:
        runtime.db.close()
        supervisor.db.close()


@pytest.mark.asyncio
async def test_antigravity_expected_patch_survives_queue_and_old_worker_terminal(agent_cfg, tmp_path):
    cfg = replace(
        agent_cfg,
        worker_root=tmp_path / "worker",
        executor_user="jarvis-test",
        antigravity_binary="/opt/test/agy",
        antigravity_allowed_models=("antigravity/gemini-4-neon-medium",),
    )
    runtime = JarvisRuntime(cfg)
    runtime.maintenance.initialize()
    runtime.db.open()
    supervisor = AgentSupervisor(cfg)
    supervisor.db.open()
    try:
        request = {
            "project": "demo",
            "executor": "antigravity",
            "model": "antigravity/gemini-4-neon-medium",
            "task_id": "expected_patch",
            "prompt": "Make the tested change.",
            "expected_result": "worktree_changes",
        }
        queued = runtime.agents.start(**request)
        assert queued["expected_result"] == "worktree_changes"
        assert runtime.agents.start(**request)["idempotent"] is True
        from jarvis_core.errors import AgentTaskConflict

        with pytest.raises(AgentTaskConflict):
            runtime.agents.start(**{**request, "expected_result": "auto"})
        task = supervisor.repository.claim_next()
        assert task is not None
        supervisor.repository.record_quota_before(task["id"], {"status": "unknown"})

        await supervisor._finalize_worker(
            task,
            {
                "task_dir": str(tmp_path),
                "stdout_path": str(tmp_path / "stdout"),
                "stderr_path": str(tmp_path / "stderr"),
            },
            {
                "state": "completed",
                "exit_code": 0,
                "stop_reason": "exit_0",
                "summary": "Merely a response.",
                "provider_outcome": {"worktree": "no_changes", "response_present": True, "diagnostic": None},
            },
        )
        result = runtime.agents.result(task["id"])
        assert result["expected_result"] == "worktree_changes"
        assert result["status"] == "failed"
        assert result["stop_reason"] == "antigravity_expected_patch_unverified"
        row = runtime.db.fetchone(
            "SELECT data_json FROM event_occurrences WHERE name='task.failed' AND data_json LIKE ?",
            (f"%{task['id']}%",),
        )
        assert row is not None
        payload = json.loads(row["data_json"])
        validate_event("task.failed", payload)
        assert payload["stop_reason"] == result["stop_reason"]
    finally:
        supervisor.db.close()
        runtime.db.close()
