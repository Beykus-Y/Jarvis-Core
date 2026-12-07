from __future__ import annotations

import asyncio
import os
import pwd
from pathlib import Path

import pytest

from jarvis_core.agents.repository import AgentRepository
from jarvis_core.agents.supervisor import AgentSupervisor
from jarvis_core.agents.worker_protocol import atomic_write_json
from jarvis_core.agents.worker_reservation import (
    make_reservation_request,
    read_reservation_request,
    write_reservation_ack,
    write_reservation_request,
)
from jarvis_core.config import Settings
from jarvis_core.timeutil import isoformat, utcnow


def _supervisor(tmp_path: Path) -> AgentSupervisor:
    worker_root = tmp_path / "worker"
    worker_root.mkdir()
    settings = Settings(
        data_dir=tmp_path / "control",
        worker_root=worker_root,
        executor_user=pwd.getpwuid(os.getuid()).pw_name,
        agent_max_concurrency=2,
        worker_heartbeat_stale_seconds=30,
    )
    return AgentSupervisor(settings)


def test_supervisor_waits_for_current_worker_ack_then_verifies_exact_task_and_run(tmp_path):
    supervisor = _supervisor(tmp_path)
    task = {"id": "task_01", "run_id": "run_01", "status": "queued", "cancel_requested": 0}

    assert supervisor._verified_task_reservation(task) is None
    request = supervisor._reservations[task["id"]]
    root = supervisor.settings.worker_root
    assert root is not None
    epoch = "epoch_" + ("w" * 32)
    atomic_write_json(
        root / "worker-identity.json",
        {
            "worker_epoch": epoch,
            "pid": os.getpid(),
            "heartbeat_at": isoformat(utcnow()),
            "max_concurrency": 2,
            "cpu_limit": 2,
            "memory_limit_mb": 2048,
        },
        root=root,
        mode=0o660,
    )
    write_reservation_ack(
        root,
        request,
        state="reserved",
        reason="within_budget",
        worker_epoch=epoch,
        memory_current_bytes=300 * 1024 * 1024,
        memory_max_bytes=2 * 1024 * 1024 * 1024,
        total_reserved_bytes=0,
        pressure_threshold_bytes=1920 * 1024 * 1024,
    )

    proof = supervisor._verified_task_reservation(task)
    assert proof is not None
    assert (proof.task_id, proof.run_id, proof.worker_epoch) == ("task_01", "run_01", epoch)

    asyncio.run(supervisor._release_task_reservation("task_01"))
    released = read_reservation_request(root, "task_01", allowed_uids={os.getuid()})
    assert released is not None and released["state"] == "release"


def test_supervisor_rejects_old_epoch_or_stale_worker_identity(tmp_path):
    supervisor = _supervisor(tmp_path)
    task = {"id": "task_01", "run_id": "run_01", "status": "queued", "cancel_requested": 0}
    assert supervisor._verified_task_reservation(task) is None


def test_supervisor_rechecks_nonce_and_epoch_under_lock_before_database_claim(tmp_path):
    supervisor = _supervisor(tmp_path)
    supervisor.db.open()
    repository = AgentRepository(supervisor.db)
    repository.create(
        task_id="task_01",
        run_id="run_01",
        request_hash="hash",
        project="demo",
        project_path=str(tmp_path),
        executor="opencode",
        provider="opencode",
        model="opencode/test-model",
        reasoning=None,
        subscription="fixture",
        prompt="fixture only",
        timeout_seconds=30,
        branch=None,
        worktree=None,
    )
    root = supervisor.settings.worker_root
    assert root is not None
    epoch = "epoch_" + ("e" * 32)
    atomic_write_json(
        root / "worker-identity.json",
        {
            "worker_epoch": epoch,
            "pid": os.getpid(),
            "heartbeat_at": isoformat(utcnow()),
            "max_concurrency": 2,
            "cpu_limit": 2,
            "memory_limit_mb": 2048,
        },
        root=root,
        mode=0o660,
    )
    task = repository.get("task_01")
    request = supervisor._ensure_task_reservation(task)
    write_reservation_ack(
        root,
        request,
        state="reserved",
        reason="within_budget",
        worker_epoch=epoch,
        memory_current_bytes=1,
        memory_max_bytes=2 * 1024 * 1024 * 1024,
        total_reserved_bytes=0,
        pressure_threshold_bytes=1920 * 1024 * 1024,
    )
    proof = supervisor._verified_task_reservation(task)
    assert proof is not None

    # A worker restart between verification and claim invalidates the old epoch.
    atomic_write_json(
        root / "worker-identity.json",
        {
            "worker_epoch": "epoch_" + ("f" * 32),
            "pid": os.getpid(),
            "heartbeat_at": isoformat(utcnow()),
            "max_concurrency": 2,
            "cpu_limit": 2,
            "memory_limit_mb": 2048,
        },
        root=root,
        mode=0o660,
    )
    assert supervisor._claim_current_reservation(proof) is None
    assert repository.get("task_01")["attempts"] == 0

    atomic_write_json(
        root / "worker-identity.json",
        {
            "worker_epoch": epoch,
            "pid": os.getpid(),
            "heartbeat_at": isoformat(utcnow()),
            "max_concurrency": 2,
            "cpu_limit": 2,
            "memory_limit_mb": 2048,
        },
        root=root,
        mode=0o660,
    )
    # A revoke/renew between initial verification and claim must invalidate the proof.
    write_reservation_request(root, request, state="release")
    try:
        assert supervisor._claim_current_reservation(proof) is None
        current = repository.get("task_01")
        assert current["status"] == "queued"
        assert current["attempts"] == 0
    finally:
        supervisor.db.close()
    request = supervisor._reservations[task["id"]]
    root = supervisor.settings.worker_root
    assert root is not None
    write_reservation_ack(
        root,
        request,
        state="reserved",
        reason="within_budget",
        worker_epoch="epoch_" + ("o" * 32),
        memory_current_bytes=1,
        memory_max_bytes=2 * 1024 * 1024 * 1024,
        total_reserved_bytes=0,
        pressure_threshold_bytes=1920 * 1024 * 1024,
    )
    atomic_write_json(
        root / "worker-identity.json",
        {
            "worker_epoch": "epoch_" + ("n" * 32),
            "pid": os.getpid(),
            "heartbeat_at": "2000-01-01T00:00:00+00:00",
            "max_concurrency": 2,
            "cpu_limit": 2,
            "memory_limit_mb": 2048,
        },
        root=root,
        mode=0o660,
    )

    assert supervisor._verified_task_reservation(task) is None


@pytest.mark.asyncio
async def test_supervisor_restart_requeues_explicitly_deferred_unstarted_reservation(tmp_path):
    root = tmp_path / "worker"
    (root / "tasks" / "task_01").mkdir(parents=True)
    settings = Settings(
        data_dir=tmp_path / "control",
        worker_root=root,
        executor_user=pwd.getpwuid(os.getuid()).pw_name,
        agent_max_concurrency=2,
    )
    supervisor = AgentSupervisor(settings)
    supervisor.db.open()
    repository = AgentRepository(supervisor.db)
    repository.create(
        task_id="task_01",
        run_id="run_01",
        request_hash="hash",
        project="demo",
        project_path=str(tmp_path),
        executor="opencode",
        provider="opencode",
        model="opencode/test-model",
        reasoning=None,
        subscription="test",
        prompt="fixture only",
        timeout_seconds=30,
        branch=None,
        worktree=None,
    )
    request = make_reservation_request(task_id="task_01", run_id="run_01", reservation_bytes=768 * 1024 * 1024)
    write_reservation_request(root, request)
    claimed = repository.claim_next()
    assert claimed is not None and claimed["attempts"] == 1
    task_dir = root / "tasks" / "task_01"
    atomic_write_json(
        task_dir / "status.json",
        {
            "state": "deferred",
            "stop_reason": "worker_memory_pressure",
            "started_at": None,
            "finished_at": isoformat(utcnow()),
        },
        root=root,
        mode=0o660,
    )
    (task_dir / "launch.json").write_text("stale", encoding="utf-8")

    try:
        await supervisor._recover_worker()
        row = repository.get("task_01")
        assert row["status"] == "queued"
        assert row["attempts"] == 0
        assert not (task_dir / "launch.json").exists()
        assert not (task_dir / "status.json").exists()
        released = read_reservation_request(root, "task_01", allowed_uids={os.getuid()})
        assert released is not None and released["state"] == "release"
    finally:
        supervisor.db.close()
