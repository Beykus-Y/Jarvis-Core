from __future__ import annotations

import asyncio
import os
import pwd
from pathlib import Path

from jarvis_core.agents.supervisor import AgentSupervisor
from jarvis_core.agents.worker_protocol import atomic_write_json
from jarvis_core.agents.worker_reservation import read_reservation_request, write_reservation_ack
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
        {"worker_epoch": epoch, "pid": os.getpid(), "heartbeat_at": isoformat(utcnow())},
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
        },
        root=root,
        mode=0o660,
    )

    assert supervisor._verified_task_reservation(task) is None
