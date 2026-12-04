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
