from __future__ import annotations

import json
import os
import stat
from datetime import datetime, timedelta, timezone

import pytest

from jarvis_core.agents.repository import AgentRepository
from jarvis_core.agents.worker_memory import WorkerSliceMemory, decide_additional_lanes
from jarvis_core.agents.worker_reservation import (
    make_reservation_request,
    read_reservation_ack,
    read_reservation_request,
    renew_reservation_request,
    reservation_guard,
    reservation_is_confirmed,
    verify_reservation,
    write_reservation_ack,
    write_reservation_request,
)
from jarvis_core.config import Settings
from jarvis_core.db import Database


def _spool(tmp_path):
    root = tmp_path / "worker"
    (root / "tasks" / "task_01").mkdir(parents=True)
    return root


def _request(*, now=None):
    return make_reservation_request(
        task_id="task_01",
        run_id="run_01",
        reservation_bytes=768 * 1024 * 1024,
        ttl_seconds=15,
        now=now or datetime.now(timezone.utc),
        nonce="nonce_" + ("a" * 32),
    )


def test_reservation_guard_inherits_setgid_spool_group_without_chown(tmp_path, monkeypatch):
    root = tmp_path / "worker"
    root.mkdir()
    root.chmod(0o2770)
    expected_gid = root.stat().st_gid

    def forbidden_chown(*_args, **_kwargs):
        raise PermissionError("RestrictSUIDSGID fixture")

    monkeypatch.setattr(os, "chown", forbidden_chown)
    monkeypatch.setattr(os, "fchown", forbidden_chown)

    with reservation_guard(root):
        lock_dir = root / ".reservation-lock"
        lock_file = lock_dir / "lock"
        assert lock_dir.stat().st_gid == expected_gid
        assert stat.S_IMODE(lock_dir.stat().st_mode) & 0o027 == 0
        assert lock_file.stat().st_gid == expected_gid
        assert stat.S_IMODE(lock_file.stat().st_mode) & 0o060 == 0o060
        assert stat.S_IMODE(lock_file.stat().st_mode) & 0o007 == 0


def test_request_ack_round_trip_is_scoped_to_task_run_nonce_and_owner(tmp_path):
    root = _spool(tmp_path)
    now = datetime.now(timezone.utc)
    request = _request(now=now)
    write_reservation_request(root, request)

    read_request = read_reservation_request(root, "task_01", allowed_uids={os.getuid()}, now=now)
    assert read_request == request
    assert read_reservation_request(root, "task_01", allowed_uids={os.getuid() + 100_000}, now=now) is None

    write_reservation_ack(
        root,
        request,
        state="reserved",
        reason="within_budget",
        worker_epoch="epoch_" + ("b" * 32),
        memory_current_bytes=300 * 1024 * 1024,
        memory_max_bytes=2 * 1024 * 1024 * 1024,
        total_reserved_bytes=0,
        pressure_threshold_bytes=2 * 1024 * 1024 * 1024,
    )
    ack = read_reservation_ack(root, request, allowed_uids={os.getuid()}, now=now)
    assert reservation_is_confirmed(request, ack, expected_worker_epoch="epoch_" + ("b" * 32))
    assert not reservation_is_confirmed(request, ack, expected_worker_epoch="epoch_" + ("c" * 32))
    assert read_reservation_ack(root, request, allowed_uids={os.getuid() + 100_000}, now=now) is None

    assert not reservation_is_confirmed({**request, "run_id": "run_other"}, ack)
    assert not reservation_is_confirmed({**request, "nonce": "nonce_other"}, ack)
    assert not reservation_is_confirmed({**request, "task_id": "task_other"}, ack)


def test_spool_paths_reject_symlinked_task_directory(tmp_path):
    root = tmp_path / "worker"
    (root / "tasks").mkdir(parents=True)
    real_dir = root / "tasks" / "real_task"
    real_dir.mkdir()
    (root / "tasks" / "task_01").symlink_to(real_dir, target_is_directory=True)
    request = _request()

    with pytest.raises(OSError):
        write_reservation_request(root, request)
    (real_dir / "reservation-request.json").write_text(json.dumps(request), encoding="utf-8")
    assert read_reservation_request(root, "task_01", allowed_uids={os.getuid()}) is None


def test_expired_request_ack_and_replayed_nonce_are_not_admissible(tmp_path):
    root = _spool(tmp_path)
    now = datetime.now(timezone.utc)
    request = _request(now=now)
    write_reservation_request(root, request)
    write_reservation_ack(
        root,
        request,
        state="reserved",
        reason="within_budget",
        worker_epoch="epoch_" + ("b" * 32),
        memory_current_bytes=1,
        memory_max_bytes=2 * 1024 * 1024 * 1024,
        total_reserved_bytes=0,
        pressure_threshold_bytes=2 * 1024 * 1024 * 1024,
    )
    expired = now + timedelta(seconds=16)

    assert read_reservation_request(root, "task_01", allowed_uids={os.getuid()}, now=expired) is None
    assert read_reservation_ack(root, request, allowed_uids={os.getuid()}, now=expired) is None
    assert not reservation_is_confirmed(request, {"state": "released"})


def test_renewal_keeps_task_token_but_invalidates_old_ack(tmp_path):
    root = _spool(tmp_path)
    now = datetime.now(timezone.utc)
    request = _request(now=now)
    write_reservation_request(root, request)
    write_reservation_ack(
        root,
        request,
        state="reserved",
        reason="within_budget",
        worker_epoch="epoch_" + ("b" * 32),
        memory_current_bytes=1,
        memory_max_bytes=2 * 1024 * 1024 * 1024,
        total_reserved_bytes=0,
        pressure_threshold_bytes=2 * 1024 * 1024 * 1024,
    )
    renewed = renew_reservation_request(request, now=now + timedelta(seconds=5))

    assert renewed["task_id"] == request["task_id"]
    assert renewed["run_id"] == request["run_id"]
    assert renewed["nonce"] == request["nonce"]
    assert renewed["expires_at"] != request["expires_at"]
    assert read_reservation_ack(root, renewed, allowed_uids={os.getuid()}, now=now) is None

    with pytest.raises(ValueError, match="expired reservation"):
        renew_reservation_request(request, now=now + timedelta(seconds=16))


def test_late_ack_cannot_overwrite_renewed_or_revoked_request(tmp_path):
    root = _spool(tmp_path)
    now = datetime.now(timezone.utc)
    old_request = _request(now=now)
    write_reservation_request(root, old_request)
    renewed = renew_reservation_request(old_request, now=now + timedelta(seconds=5))
    write_reservation_request(root, renewed)

    assert not write_reservation_ack(
        root,
        old_request,
        state="reserved",
        reason="within_budget",
        worker_epoch="epoch_" + ("b" * 32),
        memory_current_bytes=1,
        memory_max_bytes=2 * 1024 * 1024 * 1024,
        total_reserved_bytes=0,
        pressure_threshold_bytes=2 * 1024 * 1024 * 1024,
    )
    assert read_reservation_ack(root, renewed, allowed_uids={os.getuid()}) is None

    write_reservation_request(root, renewed, state="release")
    assert not write_reservation_ack(
        root,
        renewed,
        state="reserved",
        reason="within_budget",
        worker_epoch="epoch_" + ("b" * 32),
        memory_current_bytes=1,
        memory_max_bytes=2 * 1024 * 1024 * 1024,
        total_reserved_bytes=0,
        pressure_threshold_bytes=2 * 1024 * 1024 * 1024,
    )
    released = {**renewed, "state": "release"}
    assert read_reservation_ack(root, released, allowed_uids={os.getuid()}) is None


def test_release_ack_and_headroom_recovery_are_explicit_not_task_failures(tmp_path):
    root = _spool(tmp_path)
    now = datetime.now(timezone.utc)
    request = _request(now=now)
    release_request = {**request, "state": "release"}
    write_reservation_request(root, request, state="release")
    write_reservation_ack(
        root,
        release_request,
        state="released",
        reason="cancelled",
        worker_epoch="epoch_" + ("b" * 32),
        memory_current_bytes=None,
        memory_max_bytes=None,
    )
    ack = read_reservation_ack(root, release_request, allowed_uids={os.getuid()}, now=now)
    assert ack is not None and ack["state"] == "released"
    assert not reservation_is_confirmed(request, ack)

    no_room = WorkerSliceMemory(current_bytes=1900, maximum_bytes=2048)
    recovered = WorkerSliceMemory(current_bytes=300, maximum_bytes=2048)
    args = {"reserved_bytes": 128, "reservation_per_lane_bytes": 768, "pressure_threshold_bytes": 1920}
    assert not decide_additional_lanes(no_room, **args).allowed
    assert decide_additional_lanes(recovered, **args).allowed


def test_worker_cannot_ack_reservation_that_exceeds_pressure_threshold(tmp_path):
    root = _spool(tmp_path)
    request = _request()
    with pytest.raises(ValueError, match="memory evidence"):
        write_reservation_ack(
            root,
            request,
            state="reserved",
            reason="within_budget",
            worker_epoch="epoch_" + ("b" * 32),
            memory_current_bytes=1900 * 1024 * 1024,
            memory_max_bytes=2 * 1024 * 1024 * 1024,
            total_reserved_bytes=128 * 1024 * 1024,
            pressure_threshold_bytes=1920 * 1024 * 1024,
        )


def test_single_slot_uses_no_reservation_handshake():
    from jarvis_core.agents.worker_reservation import reservation_required

    assert reservation_required(1) is False
    assert reservation_required(2) is True
    assert reservation_required(3) is True
    with pytest.raises(ValueError):
        reservation_required(0)


def test_claim_reserved_task_matches_exact_queued_task_and_run_transactionally(tmp_path):
    root = _spool(tmp_path)
    now = datetime.now(timezone.utc)
    request = _request(now=now)
    write_reservation_request(root, request)
    write_reservation_ack(
        root,
        request,
        state="reserved",
        reason="within_budget",
        worker_epoch="epoch_" + ("b" * 32),
        memory_current_bytes=1,
        memory_max_bytes=2 * 1024 * 1024 * 1024,
        total_reserved_bytes=0,
        pressure_threshold_bytes=2 * 1024 * 1024 * 1024,
    )
    ack = read_reservation_ack(root, request, allowed_uids={os.getuid()}, now=now)
    proof = verify_reservation(request, ack, expected_worker_epoch="epoch_" + ("b" * 32), now=now)
    assert proof is not None
    assert (
        verify_reservation(
            {**request, "run_id": "run_other"},
            ack,
            expected_worker_epoch="epoch_" + ("b" * 32),
            now=now,
        )
        is None
    )
    assert (
        verify_reservation(
            request,
            ack,
            expected_worker_epoch="epoch_" + ("c" * 32),
            now=now,
        )
        is None
    )
    assert (
        verify_reservation(
            request,
            ack,
            expected_worker_epoch="epoch_" + ("b" * 32),
            now=now + timedelta(seconds=16),
        )
        is None
    )

    database = Database(Settings(data_dir=tmp_path).database_path)
    database.open()
    repository = AgentRepository(database)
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
    try:
        assert repository.get("task_01")["status"] == "queued"
        assert repository.get("task_01")["attempts"] == 0

        repository.db.execute("UPDATE agent_tasks SET cancel_requested=1 WHERE id='task_01'")
        assert repository.claim_reserved(proof) is None
        assert repository.get("task_01")["attempts"] == 0
        repository.db.execute("UPDATE agent_tasks SET cancel_requested=0 WHERE id='task_01'")

        claimed = repository.claim_reserved(proof)
        assert claimed is not None
        assert claimed["status"] == "starting"
        assert claimed["attempts"] == 1
        assert repository.claim_reserved(proof) is None
        assert repository.get("task_01")["attempts"] == 1
    finally:
        database.close()


def test_deferred_reserved_claim_returns_unstarted_task_without_spending_attempt(tmp_path):
    database = Database(Settings(data_dir=tmp_path).database_path)
    database.open()
    repository = AgentRepository(database)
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
    try:
        claimed = repository.claim_next()
        assert claimed is not None and claimed["attempts"] == 1
        assert repository.defer_reserved_start("task_01", "run_other") is False
        assert repository.defer_reserved_start("task_01", "run_01") is True
        queued = repository.get("task_01")
        assert queued["status"] == "queued"
        assert queued["attempts"] == 0
        assert queued["started_event_emitted"] == 0

        assert repository.claim_next() is not None
        repository.db.execute("UPDATE agent_tasks SET started_event_emitted=1 WHERE id='task_01'")
        assert repository.defer_reserved_start("task_01", "run_01") is False
    finally:
        database.close()


def test_ack_rechecks_explicit_control_owner_not_spool_owner(tmp_path):
    root = _spool(tmp_path)
    request = _request()
    write_reservation_request(root, request)
    args = dict(
        state="rejected",
        reason="memory_unknown",
        worker_epoch="epoch_" + ("b" * 32),
        memory_current_bytes=None,
        memory_max_bytes=None,
    )
    # The kernel UID of the control writer must match, even if a different
    # UID owns the spool root. Never fall back to accepting an unrelated UID.
    assert not write_reservation_ack(root, request, control_uid=os.getuid() + 100_000, **args)
    assert write_reservation_ack(root, request, control_uid=os.getuid(), **args)
    assert read_reservation_ack(root, request, allowed_uids={os.getuid()}) is not None
