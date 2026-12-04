from __future__ import annotations

import asyncio

import pytest

from jarvis_core.executors import (
    ExecutorCapabilities,
    ExecutorRegistry,
    SimulatedTestExecutor,
)
from jarvis_core.runtime import JarvisRuntime
from jarvis_core.tasks import TaskService


class _UnsafeExecutor:
    name = "unsafe.test"
    capabilities = ExecutorCapabilities(name="unsafe.test", real_ai_models=True)

    async def execute(self, request):
        raise AssertionError("must not execute")


def test_executor_registry_has_no_fallback():
    registry = ExecutorRegistry()
    executor = SimulatedTestExecutor()
    registry.register(executor)
    assert registry.names() == ["test.simulated"]
    assert registry.get("test.simulated") is executor
    with pytest.raises(KeyError):
        registry.get("missing")
    with pytest.raises(ValueError):
        registry.register(SimulatedTestExecutor())


def test_unsafe_executor_is_rejected(settings):
    runtime = JarvisRuntime(settings)
    with pytest.raises(ValueError, match="simulation"):
        TaskService(runtime.db, runtime.events, settings, executor=_UnsafeExecutor())


@pytest.mark.asyncio
async def test_task_completes_and_event_is_emitted_once(settings):
    runtime = JarvisRuntime(settings)
    await runtime.start()
    try:
        task = await runtime.tasks.register_test_task(delay_seconds=0.1, label="unit")
        assert task["status"] == "scheduled"
        await asyncio.sleep(0.4)
        status = runtime.tasks.get_task(task["task_id"])
        assert status["status"] == "completed"
        assert status["event_emitted"] is True
        assert runtime.db.scalar("SELECT COUNT(*) FROM event_occurrences") == 1

        # A duplicate completion (for example from a retry) must not emit again.
        await runtime.tasks.complete_test_task(task["task_id"])
        assert runtime.db.scalar("SELECT COUNT(*) FROM event_occurrences") == 1
        assert runtime.db.scalar("SELECT COUNT(*) FROM metrics WHERE name='tasks.completed'") == 1
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_restart_repairs_completion_event_outbox(settings):
    first = JarvisRuntime(settings)
    await first.start()
    await first.tasks.register_test_task(delay_seconds=0.1, label="outbox")
    await asyncio.sleep(0.4)
    task_id = first.db.scalar("SELECT id FROM tasks LIMIT 1")
    # Simulate a crash after the task row committed but before its outbox event became visible.
    first.db.execute("DELETE FROM event_occurrences")
    first.db.execute("UPDATE tasks SET event_emitted=0 WHERE id=?", (task_id,))
    await first.stop()

    second = JarvisRuntime(settings)
    await second.start()
    try:
        assert second.db.scalar("SELECT COUNT(*) FROM event_occurrences") == 1
        assert second.db.scalar("SELECT event_emitted FROM tasks WHERE id=?", (task_id,)) == 1
    finally:
        await second.stop()


@pytest.mark.asyncio
async def test_expired_subscription_is_deactivated_on_restart(settings):
    runtime = JarvisRuntime(settings)
    await runtime.start()
    try:
        runtime.db.execute(
            "INSERT INTO subscriptions(id, principal, name, arguments_json, callback_url, secret_encrypted, "
            "active, created_at, updated_at, expires_at) VALUES(?,?,?,?,?,?,1,?,?,?)",
            (
                "sub_expired",
                "local",
                "task.completed",
                "{}",
                "http://127.0.0.1:9/hook",
                b"unused",
                "2026-01-01T00:00:00.000Z",
                "2026-01-01T00:00:00.000Z",
                "2026-01-01T00:00:01.000Z",
            ),
        )
    finally:
        await runtime.stop()

    second = JarvisRuntime(settings)
    await second.start()
    try:
        assert second.db.scalar("SELECT active FROM subscriptions WHERE id='sub_expired'") == 0
    finally:
        await second.stop()
