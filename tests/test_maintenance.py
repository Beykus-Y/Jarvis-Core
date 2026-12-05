from __future__ import annotations

import asyncio
import multiprocessing
import sqlite3
import time
from pathlib import Path

import pytest

from jarvis_core.auth import hash_password
from jarvis_core.db import Database
from jarvis_core.maintenance import MaintenanceError, MaintenanceFenced, MaintenanceGate
from jarvis_core.runtime import JarvisRuntime


def _begin_in_child(path: str, result) -> None:
    state = MaintenanceGate(Path(path)).begin_drain()
    result.put(state["mode"])


def test_gate_serializes_admission_with_a_second_process(tmp_path):
    gate = MaintenanceGate(tmp_path / "maintenance.sqlite3")
    gate.initialize()
    ctx = multiprocessing.get_context("spawn")
    result = ctx.Queue()
    with gate.admission():
        process = ctx.Process(target=_begin_in_child, args=(str(gate.path), result))
        process.start()
        time.sleep(0.2)
        assert result.empty()
    process.join(timeout=5)
    assert process.exitcode == 0
    assert result.get(timeout=1) == "draining"
    with pytest.raises(MaintenanceFenced), gate.admission():
        pass


def test_read_status_and_mutations_do_not_initialize_missing_fence(tmp_path):
    gate = MaintenanceGate(tmp_path / "not-created" / "maintenance.sqlite3")
    with pytest.raises(MaintenanceError):
        gate.status()
    with pytest.raises(MaintenanceError):
        gate.begin_drain()
    assert not gate.path.parent.exists()


@pytest.mark.asyncio
async def test_runtime_status_is_unknown_without_initializing_fence(settings):
    runtime = JarvisRuntime(settings)
    status = await runtime.maintenance_status()
    assert status["mode"] == "unknown"
    assert status["state"] == "unavailable"
    assert not runtime.maintenance.path.exists()
    assert not runtime.maintenance._marker.exists()


@pytest.mark.asyncio
async def test_cancelled_async_admission_releases_fence_for_drain(tmp_path):
    gate = MaintenanceGate(tmp_path / "maintenance.sqlite3")
    gate.initialize()
    entered = asyncio.Event()

    async def hold_admission():
        async with gate.async_admission():
            entered.set()
            await asyncio.Event().wait()

    admitted = asyncio.create_task(hold_admission())
    await entered.wait()
    drain = asyncio.create_task(asyncio.to_thread(gate.begin_drain))
    await asyncio.sleep(0.05)
    assert not drain.done()
    admitted.cancel()
    with pytest.raises(asyncio.CancelledError):
        await admitted
    assert (await asyncio.wait_for(drain, timeout=2))["mode"] == "draining"


@pytest.mark.asyncio
async def test_status_reports_corrupt_fence_without_repairing_it(settings):
    runtime = JarvisRuntime(settings)
    runtime.maintenance.initialize()
    conn = sqlite3.connect(runtime.maintenance.path)
    conn.execute("UPDATE maintenance_state SET mode='corrupt' WHERE singleton=1")
    conn.commit()
    conn.close()

    status = await runtime.maintenance_status()
    assert status["mode"] == "unknown"
    check = sqlite3.connect(runtime.maintenance.path)
    assert check.execute("SELECT mode FROM maintenance_state WHERE singleton=1").fetchone()[0] == "corrupt"
    check.close()


@pytest.mark.asyncio
async def test_drain_timeout_keeps_running_task_and_resume_reopens_gate(settings):
    runtime = JarvisRuntime(settings)
    await runtime.start()
    try:
        task = await runtime.tasks.register_test_task(delay_seconds=0.4, label="finish during drain")
        timed_out = await runtime.begin_maintenance(0.01)
        assert timed_out["state"] == "drain_timeout"
        assert timed_out["mode"] == "draining"
        assert timed_out["active_tasks"] == 1
        assert runtime.tasks.get_task(task["task_id"])["status"] in {"scheduled", "completed"}

        completed = await runtime.begin_maintenance(2.0)
        assert completed["mode"] == "health_only"
        assert completed["active_tasks"] == 0
        assert runtime.db._read_only is True
        with pytest.raises(sqlite3.OperationalError):
            runtime.db.execute("DELETE FROM tasks WHERE id=?", (task["task_id"],))
        with pytest.raises(MaintenanceFenced):
            await runtime.tasks.register_test_task(delay_seconds=0.1, label="must remain fenced")

        resumed = await runtime.resume_maintenance(completed["generation"])
        assert resumed["mode"] == "normal"
        assert resumed["accepting_work"] is True
        accepted = await runtime.tasks.register_test_task(delay_seconds=0.1, label="after resume")
        assert accepted["status"] == "scheduled"
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_health_only_start_skips_oauth_cleanup_and_task_recovery(settings):
    from dataclasses import replace

    oauth_settings = replace(settings, auth_mode="oauth", oauth_password_hash=hash_password("test-owner-password"))
    db = Database(oauth_settings.database_path)
    db.open()
    db.execute(
        "INSERT INTO tasks(id,kind,label,status,created_at,complete_at) VALUES(?,?,?,?,?,?)",
        ("task_pending", "simulation", None, "scheduled", "2020-01-01T00:00:00Z", "2020-01-01T00:01:00Z"),
    )
    db.execute(
        "INSERT INTO oauth_pending_authorizations(id,client_id,scopes_json,code_challenge,redirect_uri,"
        "redirect_uri_provided_explicitly,resource,state,subject,created_at,expires_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        ("expired-auth", "client", "[]", "challenge", "http://localhost/callback", 1, None, None, "owner", 0, 1),
    )
    db.close()
    gate = MaintenanceGate(oauth_settings.data_dir / "maintenance.sqlite3")
    gate.initialize()
    draining = gate.begin_drain()
    gate.enter_health_only_if_idle(draining["generation"], lambda: 0)

    runtime = JarvisRuntime(oauth_settings)
    await runtime.start()
    try:
        assert (await runtime.maintenance_status())["mode"] == "health_only"
        assert runtime.tasks._tasks == {}
        assert runtime.events._worker is None
        assert runtime.db._read_only is True
        assert runtime.db.scalar("SELECT COUNT(*) FROM oauth_pending_authorizations WHERE id='expired-auth'") == 1
        with pytest.raises(sqlite3.OperationalError):
            runtime.db.execute("DELETE FROM oauth_pending_authorizations WHERE id='expired-auth'")
        assert runtime.secret_box._key is None
    finally:
        await runtime.stop()
    check = Database(oauth_settings.database_path)
    check.open(read_only=True)
    assert check.scalar("SELECT COUNT(*) FROM tasks WHERE id='task_pending' AND status='scheduled'") == 1
    check.close()


@pytest.mark.asyncio
async def test_oauth_middleware_rejects_writes_while_health_only(settings):
    from jarvis_core.app import OAuthMaintenanceFence

    gate = MaintenanceGate(settings.data_dir / "maintenance.sqlite3")
    gate.initialize()
    draining = gate.begin_drain()
    gate.enter_health_only_if_idle(draining["generation"], lambda: 0)

    class RuntimeStub:
        maintenance = gate

    called = False

    async def app(_scope, _receive, _send):
        nonlocal called
        called = True

    middleware = OAuthMaintenanceFence(app, RuntimeStub())
    messages = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        messages.append(message)

    await middleware({"type": "http", "path": "/token", "method": "POST", "headers": []}, receive, send)
    assert not called
    assert next(msg["status"] for msg in messages if msg["type"] == "http.response.start") == 503


@pytest.mark.asyncio
async def test_resume_rejects_unknown_or_active_database_without_opening_writes(settings):
    from dataclasses import replace

    missing_settings = replace(settings, db_path=settings.data_dir / "missing.sqlite3")
    gate = MaintenanceGate(missing_settings.data_dir / "maintenance.sqlite3")
    gate.initialize()
    draining = gate.begin_drain()
    gate.enter_health_only_if_idle(draining["generation"], lambda: 0)
    runtime = JarvisRuntime(missing_settings)
    await runtime.start()
    try:
        status = await runtime.maintenance_status()
        assert status["mode"] == "health_only"
        assert status["active_tasks_known"] is False
        with pytest.raises(MaintenanceError):
            await runtime.resume_maintenance(draining["generation"])
        assert gate.status()["mode"] == "health_only"
        assert not missing_settings.database_path.exists()
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_resume_rejects_restored_active_task(settings):
    db = Database(settings.database_path)
    db.open()
    db.execute(
        "INSERT INTO tasks(id,kind,label,status,created_at,complete_at) VALUES(?,?,?,?,?,?)",
        ("restored_pending", "simulation", None, "scheduled", "2020-01-01T00:00:00Z", "2020-01-01T00:01:00Z"),
    )
    db.close()
    gate = MaintenanceGate(settings.data_dir / "maintenance.sqlite3")
    gate.initialize()
    draining = gate.begin_drain()
    gate.enter_health_only_if_idle(draining["generation"], lambda: 0)
    runtime = JarvisRuntime(settings)
    await runtime.start()
    try:
        with pytest.raises(MaintenanceFenced):
            await runtime.resume_maintenance(draining["generation"])
        status = await runtime.maintenance_status()
        assert status["mode"] == "health_only"
        assert status["active_tasks"] == 1
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_resume_cancellation_rolls_back_generation_and_keeps_db_read_only(settings):
    runtime = JarvisRuntime(settings)
    await runtime.start()
    try:
        fenced = await runtime.begin_maintenance(2)
        entered = asyncio.Event()

        async def wait_during_resume(*_args, **_kwargs):
            entered.set()
            await asyncio.Event().wait()

        runtime._start_maintenance_background = wait_during_resume
        resume = asyncio.create_task(runtime.resume_maintenance(fenced["generation"]))
        await entered.wait()
        resume.cancel()
        with pytest.raises(asyncio.CancelledError):
            await resume

        state = runtime.maintenance.status()
        assert state["mode"] == "health_only"
        assert state["generation"] == fenced["generation"]
        assert runtime.db._read_only is True
        with pytest.raises(MaintenanceFenced):
            await runtime.tasks.register_test_task(delay_seconds=0.1, label="still fenced")
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_concurrent_resume_allows_only_one_matching_generation(settings):
    runtime = JarvisRuntime(settings)
    await runtime.start()
    try:
        fenced = await runtime.begin_maintenance(2)
        results = await asyncio.gather(
            runtime.resume_maintenance(fenced["generation"]),
            runtime.resume_maintenance(fenced["generation"]),
            return_exceptions=True,
        )
        assert sum(isinstance(result, dict) and result["mode"] == "normal" for result in results) == 1
        assert sum(isinstance(result, MaintenanceFenced) for result in results) == 1
    finally:
        await runtime.stop()


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        (RuntimeError("injected post-commit startup failure"), "pending_task_resume_failed"),
        (asyncio.CancelledError(), "pending_task_resume_cancelled"),
    ],
)
@pytest.mark.asyncio
async def test_resume_post_commit_failure_reports_actual_open_fence(settings, failure, reason):
    runtime = JarvisRuntime(settings)
    await runtime.start()
    try:
        fenced = await runtime.begin_maintenance(2)

        async def fail_after_commit():
            raise failure

        runtime.tasks.resume_pending = fail_after_commit
        outcome = await runtime.resume_maintenance(fenced["generation"])

        assert runtime.maintenance.status()["mode"] == "normal"
        assert runtime.db._read_only is False
        assert outcome["mode"] == "normal"
        assert outcome["accepting_work"] is True
        assert outcome["state"] == "degraded"
        assert outcome["outcome"] == "committed"
        assert outcome["degraded_reason"] == reason
        assert outcome["manual_recovery_required"] is True
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_begin_waits_for_in_progress_resume_transition(settings):
    runtime = JarvisRuntime(settings)
    await runtime.start()
    try:
        fenced = await runtime.begin_maintenance(2)
        entered = asyncio.Event()
        release = asyncio.Event()
        start_background = runtime._start_maintenance_background

        async def delayed_start(*args, **kwargs):
            entered.set()
            await release.wait()
            await start_background(*args, **kwargs)

        runtime._start_maintenance_background = delayed_start
        resume = asyncio.create_task(runtime.resume_maintenance(fenced["generation"]))
        await entered.wait()
        drain = asyncio.create_task(runtime.begin_maintenance(2))
        await asyncio.sleep(0.05)
        assert not drain.done()

        release.set()
        resumed = await resume
        drained = await drain
        assert resumed["mode"] == "normal"
        assert resumed["outcome"] == "committed"
        assert drained["mode"] == "health_only"
        assert runtime.maintenance.status()["mode"] == "health_only"
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_status_separates_task_and_transient_effect_evidence(settings):
    runtime = JarvisRuntime(settings)
    await runtime.start()
    task_token = runtime.maintenance.start_worker_activity("task-finalizer")
    effect_token = runtime.maintenance.start_background_activity("monitor_pass")
    try:
        status = await runtime.maintenance_status()
        assert status["active_tasks"] == 1
        assert status["active_effects"] == 1
        assert status["active"] == 2
        assert status["active_tasks_known"] is True
    finally:
        runtime.maintenance.finish_worker_activity(task_token)
        runtime.maintenance.finish_worker_activity(effect_token)
        await runtime.stop()


@pytest.mark.asyncio
async def test_supervisor_health_only_start_has_no_background_workers(settings):
    from jarvis_core.agents.supervisor import AgentSupervisor

    gate = MaintenanceGate(settings.data_dir / "maintenance.sqlite3")
    gate.initialize()
    draining = gate.begin_drain()
    gate.enter_health_only_if_idle(draining["generation"], lambda: 0)
    supervisor = AgentSupervisor(settings)
    process = asyncio.create_task(supervisor.run())
    try:
        await asyncio.sleep(0.1)
        assert supervisor.db._connection is None
        assert supervisor.events._worker is None
        assert supervisor._monitor_task is None
        assert supervisor._state_task is None
    finally:
        supervisor._stop.set()
        await asyncio.wait_for(process, timeout=5)


@pytest.mark.asyncio
async def test_running_supervisor_closes_database_writer_after_health_only(settings):
    from jarvis_core.agents.supervisor import AgentSupervisor

    runtime = JarvisRuntime(settings)
    await runtime.start()
    supervisor = AgentSupervisor(settings)
    process = asyncio.create_task(supervisor.run())
    try:
        deadline = asyncio.get_running_loop().time() + 5
        while asyncio.get_running_loop().time() < deadline:
            monitor = supervisor._monitor_task
            delivery = supervisor.events._worker
            state = supervisor._state_task
            if (
                supervisor.db._connection is not None
                and monitor is not None
                and not monitor.done()
                and delivery is not None
                and not delivery.done()
                and state is not None
                and not state.done()
            ):
                break
            await asyncio.sleep(0.02)
        assert supervisor.db._connection is not None
        assert supervisor._monitor_task is not None and not supervisor._monitor_task.done()
        assert supervisor.events._worker is not None and not supervisor.events._worker.done()
        assert supervisor._state_task is not None and not supervisor._state_task.done()

        result = await runtime.begin_maintenance(5)
        assert result["mode"] == "health_only"
        assert runtime.db._read_only is True

        deadline = asyncio.get_running_loop().time() + 5
        while supervisor.db._connection is not None and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.02)
        assert supervisor.db._connection is None
    finally:
        supervisor._stop.set()
        await asyncio.wait_for(process, timeout=5)
        await runtime.stop()
