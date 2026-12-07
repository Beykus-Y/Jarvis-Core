"""Safe simulated task lifecycle and restart recovery."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from contextlib import suppress
from datetime import timedelta
from typing import Any

from .config import Settings
from .db import Database
from .errors import TaskNotFoundError
from .events import EventService
from .executors import (
    SIMULATION_MESSAGE,
    ExecutionRequest,
    ExecutorAdapter,
    SimulatedTestExecutor,
)
from .maintenance import MaintenanceGate
from .timeutil import isoformat, parse_iso, utcnow

logger = logging.getLogger(__name__)


class TaskService:
    def __init__(
        self,
        db: Database,
        events: EventService,
        settings: Settings,
        *,
        maintenance: MaintenanceGate | None = None,
        executor: ExecutorAdapter | None = None,
    ) -> None:
        self.db = db
        self.events = events
        self.settings = settings
        self.maintenance = maintenance or MaintenanceGate(settings.data_dir / "maintenance.sqlite3")
        self.executor = executor or SimulatedTestExecutor()
        capabilities = self.executor.capabilities
        if (
            capabilities.real_ai_models
            or capabilities.arbitrary_shell
            or capabilities.arbitrary_file_access
            or capabilities.outbound_network
        ):
            raise ValueError("Simulation mode permits only bounded simulation executors")
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._stopping = False

    # ------------------------------------------------------------------ public API

    async def register_test_task(self, *, delay_seconds: float, label: str | None) -> dict[str, Any]:
        if label is not None:
            label = label.strip() or None
            if label is not None and (len(label) > 200 or any(ord(ch) < 0x20 for ch in label)):
                raise ValueError("label must be at most 200 characters and contain no control characters")
        delay = max(
            self.settings.task_min_delay_seconds, min(float(delay_seconds), self.settings.task_max_delay_seconds)
        )
        now = utcnow()
        complete_at = now + timedelta(seconds=delay)
        task_id = "task_" + uuid.uuid4().hex[:20]
        async with self.maintenance.async_admission():
            self.db.execute(
                "INSERT INTO tasks(id, kind, label, status, created_at, complete_at) VALUES(?,?,?,?,?,?)",
                (task_id, self.executor.name, label, "scheduled", isoformat(now), isoformat(complete_at)),
            )
            self.db.record_metric("tasks.created", at=isoformat(now))
        self._schedule(task_id, isoformat(complete_at))
        return self.get_task(task_id)

    def get_task(self, task_id: str) -> dict[str, Any]:
        task = self._read_task(task_id)
        if task is None:
            raise TaskNotFoundError(task_id)
        return self._task_view(task)

    def get_task_result(self, task_id: str) -> dict[str, Any]:
        task = self._read_task(task_id)
        if task is None:
            raise TaskNotFoundError(task_id)
        view = self._task_view(task)
        if task["status"] != "completed":
            view["available"] = False
            view["result"] = None
            return view
        view["available"] = True
        view["result"] = json.loads(task["result_json"]) if task["result_json"] else None
        return view

    async def resume_pending(self) -> None:
        """Resume scheduled tasks and repair the completion-event outbox after restart."""

        self._stopping = False
        self._recover_event_backlog()
        rows = self.db.fetchall("SELECT id, complete_at FROM tasks WHERE status='scheduled' ORDER BY complete_at")
        for row in rows:
            self._schedule(row["id"], row["complete_at"])
        if rows:
            logger.info("Resumed %d scheduled test task(s)", len(rows))

    async def shutdown(self) -> None:
        self._stopping = True
        pending = list(self._tasks.values())
        self._tasks.clear()
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    def counts(self) -> dict[str, int]:
        rows = self.db.fetchall("SELECT status, COUNT(*) AS count FROM tasks GROUP BY status")
        return {row["status"]: int(row["count"]) for row in rows}

    # ------------------------------------------------------------------- internal

    def _read_task(self, task_id: str):
        return self.db.fetchone("SELECT * FROM tasks WHERE id=?", (task_id,))

    def _task_view(self, task) -> dict[str, Any]:
        return {
            "task_id": task["id"],
            "kind": task["kind"],
            "label": task["label"],
            "status": task["status"],
            "created_at": task["created_at"],
            "complete_at": task["complete_at"],
            "completed_at": task["completed_at"],
            "result_available": task["status"] == "completed" and bool(task["result_json"]),
            "event_emitted": bool(task["event_emitted"]),
        }

    def _schedule(self, task_id: str, complete_at: str) -> None:
        if self._stopping or task_id in self._tasks:
            return
        coroutine = self._run_task(task_id, complete_at)
        task = asyncio.create_task(coroutine, name=f"jarvis-task-{task_id}")
        self._tasks[task_id] = task

        def _done(completed: asyncio.Task[None]) -> None:
            self._tasks.pop(task_id, None)
            if completed.cancelled():
                return
            if exc := completed.exception():
                logger.error("Test task %s failed unexpectedly: %s", task_id, type(exc).__name__)

        task.add_done_callback(_done)

    async def _run_task(self, task_id: str, complete_at: str) -> None:
        try:
            delay = (parse_iso(complete_at) - utcnow()).total_seconds()
            if delay > 0:
                await asyncio.sleep(delay)
            for attempt in range(3):
                try:
                    await self.complete_test_task(task_id)
                    return
                except Exception:
                    logger.exception("Failed to complete test task %s (attempt %d)", task_id, attempt + 1)
                    if attempt < 2:
                        await asyncio.sleep(1.0)
        except asyncio.CancelledError:
            raise

    async def complete_test_task(self, task_id: str) -> bool:
        """Run the bounded adapter and atomically persist completion plus outbox event."""

        task = self._read_task(task_id)
        if task is None or task["status"] in {"cancelled", "failed"}:
            return False

        now = utcnow()
        if task["status"] != "completed":
            completed_at = isoformat(now)
            execution = await self.executor.execute(
                ExecutionRequest(
                    task_id=task_id,
                    label=task["label"],
                    completed_at=completed_at,
                )
            )
            result_json = json.dumps(execution.output, ensure_ascii=False)
            event_message = execution.summary
        else:
            completed_at = task["completed_at"] or isoformat(now)
            result_json = task["result_json"]
            event_message = SIMULATION_MESSAGE
            if result_json:
                with suppress(ValueError, AttributeError):
                    event_message = json.loads(result_json).get("message", SIMULATION_MESSAGE)

        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if row is None or row["status"] in {"cancelled", "failed"}:
                return False
            if row["status"] != "completed":
                conn.execute(
                    "UPDATE tasks SET status='completed', completed_at=?, result_json=?, "
                    "started_at=COALESCE(started_at, ?) WHERE id=?",
                    (completed_at, result_json, completed_at, task_id),
                )
                row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not row["event_emitted"]:
                completed_at = row["completed_at"] or completed_at
                event_id = "evt_" + uuid.uuid4().hex
                data = {
                    "task_id": task_id,
                    "status": "completed",
                    "label": row["label"],
                    "completed_at": completed_at,
                    "result_available": bool(row["result_json"]),
                    "message": event_message,
                }
                self.events.emit_in_transaction(
                    conn,
                    event_id=event_id,
                    name="task.completed",
                    data=data,
                    occurred_at=completed_at,
                )
                conn.execute("UPDATE tasks SET event_emitted=1 WHERE id=?", (task_id,))
                conn.execute(
                    "INSERT INTO metrics(name, value, labels_json, recorded_at) VALUES(?,?,?,?)",
                    ("tasks.completed", 1, None, isoformat(now)),
                )
        self.events.wake()
        return True

    def _recover_event_backlog(self) -> None:
        rows = self.db.fetchall(
            "SELECT id FROM tasks WHERE status='completed' AND event_emitted=0 ORDER BY completed_at LIMIT 1000"
        )
        for row in rows:
            now = utcnow()
            with self.db.transaction() as conn:
                task = conn.execute("SELECT * FROM tasks WHERE id=?", (row["id"],)).fetchone()
                if task is None or task["event_emitted"]:
                    continue
                event_id = "evt_" + uuid.uuid4().hex
                data = {
                    "task_id": task["id"],
                    "status": "completed",
                    "label": task["label"],
                    "completed_at": task["completed_at"] or isoformat(now),
                    "result_available": bool(task["result_json"]),
                    "message": SIMULATION_MESSAGE,
                }
                self.events.emit_in_transaction(
                    conn,
                    event_id=event_id,
                    name="task.completed",
                    data=data,
                    occurred_at=task["completed_at"] or isoformat(now),
                )
                conn.execute("UPDATE tasks SET event_emitted=1 WHERE id=?", (task["id"],))
        if rows:
            self.events.wake()
            logger.info("Recovered %d completion event(s) from the outbox backlog", len(rows))
