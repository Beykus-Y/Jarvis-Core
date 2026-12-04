from __future__ import annotations

import json
import os
import stat
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest
from conftest import FakeOpenCode, make_git_project

from jarvis_core.agents.supervisor import AgentSupervisor
from jarvis_core.agents.util import (
    allowed_spool_uids,
    secure_atomic_write,
    secure_read_bytes,
    secure_read_json,
)
from jarvis_core.agents.worker import AgentWorker, WorkerConfig
from jarvis_core.agents.worker_protocol import (
    WorkerProtocolError,
    build_spec,
    read_json,
    validate_spec_paths,
)


def _spec(root: Path, task_dir: Path, **overrides: str) -> dict:
    spec = {
        "task_id": "agent_1",
        "run_id": "run_1",
        "task_dir": str(task_dir),
        "cwd": str(root / "worktrees" / "demo"),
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
    spec.update(overrides)
    return spec


def test_secure_read_rejects_symlink_and_outside_paths(tmp_path):
    root = tmp_path / "worker"
    task_dir = root / "tasks" / "agent_1"
    task_dir.mkdir(parents=True)
    victim = tmp_path / "control-secret"
    victim.write_text('{"secret": true}')
    (task_dir / "status.json").symlink_to(victim)

    uids = allowed_spool_uids(None)
    assert secure_read_json(root, task_dir / "status.json", allowed_uids=uids) is None
    assert secure_read_bytes(root, victim, allowed_uids=uids) is None
    assert secure_read_bytes(root, root / ".." / "control-secret", allowed_uids=uids) is None


def test_secure_read_rejects_world_writable_files(tmp_path):
    root = tmp_path / "worker"
    task_dir = root / "tasks" / "agent_1"
    task_dir.mkdir(parents=True)
    target = task_dir / "status.json"
    target.write_text('{"state": "completed"}')
    os.chmod(target, 0o666)

    assert secure_read_json(root, target, allowed_uids=allowed_spool_uids(None)) is None


def test_secure_read_rejects_unexpected_owner(tmp_path, monkeypatch):
    root = tmp_path / "worker"
    task_dir = root / "tasks" / "agent_1"
    task_dir.mkdir(parents=True)
    target = task_dir / "status.json"
    target.write_text('{"state": "completed"}')

    real_fstat = os.fstat

    def fake_fstat(fd):
        info = real_fstat(fd)
        values = list(info)
        values[stat.ST_UID] = info.st_uid + 1
        return os.stat_result(values)

    monkeypatch.setattr(os, "fstat", fake_fstat)
    assert secure_read_json(root, target, allowed_uids={os.getuid()}) is None


def test_secure_atomic_write_does_not_follow_target_symlink(tmp_path):
    root = tmp_path / "worker"
    task_dir = root / "tasks" / "agent_1"
    task_dir.mkdir(parents=True)
    victim = tmp_path / "victim"
    victim.write_text("unchanged")
    target = task_dir / "launch.json"
    target.symlink_to(victim)

    secure_atomic_write(root, target, b'{"safe": true}', mode=0o640)

    assert victim.read_text() == "unchanged"
    assert not target.is_symlink()
    assert json.loads(target.read_text()) == {"safe": True}


def test_worker_protocol_rejects_symlink_component_inside_root(tmp_path):
    root = tmp_path / "worker"
    task_dir = root / "tasks" / "agent_1"
    task_dir.mkdir(parents=True)
    outside = tmp_path / "outside.log"
    outside.write_text("x")
    (task_dir / "stdout.log").symlink_to(outside)
    spec = _spec(root, task_dir)

    with pytest.raises(WorkerProtocolError, match="symlink|escapes"):
        validate_spec_paths(spec, root)

    # A spec symlink is rejected even when its resolved target stays in root.
    (task_dir / "stdout.log").unlink()
    inner = task_dir / "stderr.log"
    inner.write_text("x")
    (task_dir / "session.json").symlink_to(inner)
    with pytest.raises(WorkerProtocolError, match="symlink"):
        validate_spec_paths(spec, root)


def test_worker_read_json_never_follows_symlink(tmp_path):
    root = tmp_path / "worker"
    task_dir = root / "tasks" / "agent_1"
    task_dir.mkdir(parents=True)
    victim = tmp_path / "victim.json"
    victim.write_text('{"argv": ["/bin/sh"]}')
    (task_dir / "launch.json").symlink_to(victim)

    assert read_json(task_dir / "launch.json", root=root, allowed_uids=None) is None


def test_isolated_worker_passes_exact_worktree_git_trust_to_child(tmp_path):
    worker_root = (tmp_path / "worker").resolve()
    project = make_git_project(worker_root / "projects", "demo")
    workdir = worker_root / "worktrees" / "agent_git_env"
    workdir.parent.mkdir(parents=True)
    base_sha = subprocess.run(
        ["git", "-C", str(project), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    subprocess.run(
        [
            "git",
            "-c",
            f"safe.directory={project}",
            "-C",
            str(project),
            "worktree",
            "add",
            "-b",
            "jarvis/agent_git_env",
            str(workdir),
            base_sha,
        ],
        check=True,
        capture_output=True,
    )
    fake = FakeOpenCode(tmp_path / "fake-bin")
    capture = tmp_path / "child-git-env.json"
    fake.set_control(capture_git_env=str(capture))
    task_dir = worker_root / "tasks" / "agent_git_env"
    task_dir.mkdir(parents=True)
    spec = build_spec(
        task={"id": "agent_git_env", "run_id": "run_git_env"},
        argv=[str(fake.path), "run"],
        cwd=workdir,
        task_dir=task_dir,
        timeout_seconds=5,
    )
    validate_spec_paths(spec, worker_root)
    worker = AgentWorker(WorkerConfig(worker_root=worker_root, home=str(tmp_path / "worker-home")))

    assert worker._execute(spec, task_dir) is True
    captured = json.loads(capture.read_text())
    assert captured == {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "safe.directory",
        "GIT_CONFIG_VALUE_0": str(workdir.resolve()),
    }
    assert capture.with_suffix(".probe").read_text() == "0"
    status = json.loads((task_dir / "status.json").read_text())
    assert status["state"] == "completed"


def test_provider_process_launch_failure_does_not_record_started_at(tmp_path):
    worker_root = (tmp_path / "worker").resolve()
    workdir = worker_root / "worktrees" / "demo"
    workdir.mkdir(parents=True)
    task_dir = worker_root / "tasks" / "agent_start_failure"
    task_dir.mkdir(parents=True)
    spec = _spec(
        worker_root,
        task_dir,
        task_id="agent_start_failure",
        cwd=str(workdir),
        argv=[str(tmp_path / "missing-opencode"), "run"],
        provider="opencode-go",
        subscription="OpenCode Go",
    )
    worker = AgentWorker(WorkerConfig(worker_root=worker_root, home=str(tmp_path / "worker-home")))

    assert worker._execute(spec, task_dir) is True
    status = json.loads((task_dir / "status.json").read_text())
    assert status["state"] == "failed"
    assert status["started_at"] is None
    assert not (task_dir / "started.json").exists()


def test_recovery_reconstructs_spec_from_sqlite_not_launch_json(settings, tmp_path):
    worker_root = (tmp_path / "worker").resolve()
    cfg = replace(
        settings,
        worker_root=worker_root,
        executor_user="jarvis-exec",
        executor_group="jarvis-worker",
        projects_root=worker_root / "projects",
        worktrees_root=worker_root / "worktrees",
        artifacts_root=worker_root / "tasks",
    )
    supervisor = AgentSupervisor(cfg)
    task_dir = worker_root / "tasks" / "agent_1"
    task_dir.mkdir(parents=True)
    task = {
        "id": "agent_1",
        "run_id": "run_1",
        "workdir": str(worker_root / "worktrees" / "demo"),
        "stdout_path": str(task_dir / "stdout.log"),
        "stderr_path": str(task_dir / "stderr.log"),
        "timeout_seconds": 10,
    }

    spec = supervisor._spec_from_row(task, task_dir)

    assert spec["task_dir"] == str(task_dir)
    assert spec["cwd"] == task["workdir"]
    assert spec["status_path"] == str(task_dir / "status.json")

    # Malicious DB path fields are discarded, not used to escape the worker root.
    hostile = dict(task)
    hostile["workdir"] = "/etc"
    hostile["stdout_path"] = "/etc/passwd"
    hostile["artifact_dir"] = "/etc"
    hardened = supervisor._spec_from_row(hostile, task_dir)
    assert hardened["cwd"] == str(task_dir)
    assert hardened["stdout_path"] == str(task_dir / "stdout.log")
    validate_spec_paths(hardened, worker_root, require_argv=False)


@pytest.mark.asyncio
async def test_recovery_ignores_worker_launch_json_and_status_symlink(settings, tmp_path):
    worker_root = (tmp_path / "worker").resolve()
    cfg = replace(
        settings,
        worker_root=worker_root,
        executor_user="jarvis-exec",
        executor_group="jarvis-worker",
        projects_root=worker_root / "projects",
        worktrees_root=worker_root / "worktrees",
        artifacts_root=worker_root / "tasks",
    )
    supervisor = AgentSupervisor(cfg)
    supervisor.db.open()
    task_id = "agent_secure"
    supervisor.repository.create(
        task_id=task_id,
        run_id="run_secure",
        request_hash="hash",
        project="demo",
        project_path=str(worker_root / "projects" / "demo"),
        executor="opencode",
        provider="opencode",
        model="opencode/test-model",
        reasoning=None,
        subscription=None,
        prompt="secret",
        timeout_seconds=10,
        branch=None,
        worktree=None,
    )
    task_dir = worker_root / "tasks" / task_id
    task_dir.mkdir(parents=True)
    victim = tmp_path / "control-secret"
    victim.write_text('{"state": "completed", "summary": "LEAKED CONTROL DATA"}')
    supervisor.db.execute(
        "UPDATE agent_tasks SET status='running', artifact_dir=?, workdir=?, stdout_path=?, stderr_path=? WHERE id=?",
        (
            str(task_dir),
            str(worker_root / "worktrees" / "demo"),
            str(task_dir / "stdout.log"),
            str(task_dir / "stderr.log"),
            task_id,
        ),
    )
    (task_dir / "launch.json").write_text(
        json.dumps(
            {
                "task_dir": "/etc",
                "cwd": "/etc",
                "stdout_path": "/etc/passwd",
                "status_path": str(victim),
                "argv": ["/bin/sh"],
                "timeout_seconds": 1,
            }
        )
    )
    (task_dir / "status.json").symlink_to(victim)

    await supervisor._recover_worker()

    row = supervisor.repository.get(task_id)
    assert row["status"] == "interrupted"
    assert "LEAKED" not in (row["result_summary"] or "")
    supervisor.db.close()
