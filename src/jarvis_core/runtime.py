"""Process-wide runtime wiring for persistence and background work."""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import suppress
from typing import Any

from .agents.service import AgentControlService
from .auth import SQLiteOAuthProvider, create_oauth_provider
from .config import Settings
from .db import Database
from .events import PRINCIPAL_LOCAL, EventService
from .maintenance import MaintenanceError, MaintenanceFenced, MaintenanceGate
from .secrets import SecretBox
from .self_update import SelfUpdateManager
from .tasks import TaskService
from .update_events import (
    UPDATE_DELIVERY_LEDGER_NAME,
    UpdateDeliveryLedger,
    UpdateOutcomeError,
    read_update_outbox,
    stable_update_event_id,
    update_event_data,
)
from .webhooks import WebhookPolicy, WebhookSender

logger = logging.getLogger(__name__)


class JarvisRuntime:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.db = Database(settings.database_path)
        self.maintenance = MaintenanceGate(settings.data_dir / "maintenance.sqlite3")
        self.secret_box = SecretBox(settings.secret_key_path)
        self.policy = WebhookPolicy(allow_loopback_http=settings.allow_loopback_http_webhooks)
        self.sender = WebhookSender(self.policy, timeout_seconds=settings.webhook_timeout_seconds)
        self.oauth_provider: SQLiteOAuthProvider | None = (
            create_oauth_provider(self.db, self.secret_box, settings) if settings.auth_mode == "oauth" else None
        )
        self.events = EventService(
            self.db,
            self.secret_box,
            self.sender,
            settings,
            principal=PRINCIPAL_LOCAL,
            maintenance=self.maintenance,
            update_delivery_ledger=UpdateDeliveryLedger(settings.data_dir / UPDATE_DELIVERY_LEDGER_NAME),
        )
        self.tasks = TaskService(self.db, self.events, settings, maintenance=self.maintenance)
        self.agents = AgentControlService(settings, self.db, self.events, self.maintenance)
        self.self_update = SelfUpdateManager(settings)
        self._started = False
        self._db_open = False
        self._started_monotonic: float | None = None
        self._maintenance_background_started = False
        self._delivery_worker_started = False
        self._outbox_task: asyncio.Task[None] | None = None
        self._maintenance_state = {"mode": "unknown", "generation": None, "updated_at": None}
        self._maintenance_lock = asyncio.Lock()

    async def start(self) -> None:
        if self._started:
            return
        try:
            self.maintenance.initialize()
            self._maintenance_state = self.maintenance.status()
        except MaintenanceError:
            self._maintenance_state = {"mode": "unknown", "generation": None, "updated_at": None}
        if self._maintenance_state["mode"] in {"normal", "draining"}:
            await asyncio.to_thread(self.maintenance.clear_stale_worker_activity)
            self.db.open()
            self._db_open = True
            await self._start_maintenance_background(
                cleanup_oauth=self._maintenance_state["mode"] == "normal",
                start_delivery_worker=self._maintenance_state["mode"] == "normal",
            )
        else:
            try:
                self.db.open(read_only=True)
                self._db_open = True
            except Exception:
                self.db.close()
        self._started = True
        self._started_monotonic = time.monotonic()
        logger.info("Jarvis Core runtime started")

    async def stop(self) -> None:
        if not self._started:
            return
        if self._outbox_task is not None:
            self._outbox_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._outbox_task
            self._outbox_task = None
        if self._maintenance_background_started:
            await self.tasks.shutdown()
            await self.events.stop_worker()
        if self._db_open:
            self.db.close()
            self._db_open = False
        self._started = False
        self._started_monotonic = None
        logger.info("Jarvis Core runtime stopped")

    async def _start_maintenance_background(
        self, *, cleanup_oauth: bool, start_delivery_worker: bool, resume_tasks: bool = True
    ) -> None:
        self.secret_box.load()
        if cleanup_oauth and self.oauth_provider is not None:
            self.oauth_provider.cleanup_expired()
        if start_delivery_worker:
            await self.import_update_outbox()
            await self.events.start_worker()
            self._delivery_worker_started = True
            if self._outbox_task is None or self._outbox_task.done():
                self._outbox_task = asyncio.create_task(self._poll_update_outbox_loop())
        if resume_tasks:
            await self.tasks.resume_pending()
        self._maintenance_background_started = True

    async def _poll_update_outbox_loop(self) -> None:
        """Periodically import terminal update outcomes written after resume."""
        while True:
            await asyncio.sleep(5.0)
            try:
                await self.import_update_outbox()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - background poll must not crash runtime
                logger.debug("Periodic update outbox poll failed", exc_info=True)

    async def import_update_outbox(self) -> int:
        """Import fixed-root updater outcomes only while ordinary writes are admitted."""
        try:
            state = self.maintenance.status()
        except MaintenanceError:
            return 0
        if state["mode"] != "normal" or not self._db_open or self.db._read_only:
            return 0
        try:
            outcomes = await asyncio.to_thread(read_update_outbox)
        except (OSError, UpdateOutcomeError):
            logger.warning("Local update outcome outbox is unavailable or invalid")
            return 0
        imported = 0
        for outcome in outcomes:
            try:
                inserted = self.events.import_update_event(
                    event_id=stable_update_event_id(outcome["update_id"]),
                    data=update_event_data(outcome),
                    occurred_at=outcome["timestamps"]["completed_at"],
                )
            except (MaintenanceError, MaintenanceFenced):
                break
            except Exception:  # noqa: BLE001 - never block runtime start on notices
                logger.warning("A local update outcome could not be imported")
                break
            imported += int(inserted)
        return imported

    async def maintenance_status(self) -> dict[str, Any]:
        try:
            state = self.maintenance.status()
        except Exception:  # fail closed; do not expose DB/path details
            return {
                "mode": "unknown",
                "accepting_work": False,
                "active": None,
                "active_tasks": None,
                "active_effects": None,
                "generation": None,
                "state": "unavailable",
            }
        try:
            counts = self._active_counts() if self._db_open else None
        except Exception:
            counts = None
        self._maintenance_state = state
        return {
            **state,
            "accepting_work": state["mode"] == "normal",
            **(counts or {"active": None, "active_tasks": None, "active_effects": None}),
            "active_tasks_known": counts is not None,
            "state": "observed",
        }

    def _active_counts(self) -> dict[str, int]:
        sim = self.db.scalar("SELECT COUNT(*) FROM tasks WHERE status IN ('scheduled','running')")
        agents = self.db.fetchall("SELECT id FROM agent_tasks WHERE status IN ('queued','starting','running')")
        live_ids = {str(row["id"]) for row in agents}
        activity_ids = self.maintenance.worker_activity_task_ids()
        live_ids.update(task_id for task_id in activity_ids if not task_id.startswith("@"))
        active_tasks = int(sim or 0) + len(live_ids)
        active_effects = self.maintenance.worker_effect_count()
        return {"active_tasks": active_tasks, "active_effects": active_effects, "active": active_tasks + active_effects}

    def _active_task_count(self) -> int:
        return self._active_counts()["active"]

    async def begin_maintenance(self, timeout_seconds: float) -> dict[str, Any]:
        async with self._maintenance_lock:
            return await self._begin_maintenance(timeout_seconds)

    async def _begin_maintenance(self, timeout_seconds: float) -> dict[str, Any]:
        timeout = max(0.0, min(float(timeout_seconds), 3600.0))
        try:
            state = await asyncio.to_thread(self.maintenance.begin_drain)
            if state["mode"] == "health_only":
                if self._maintenance_background_started:
                    await self.tasks.shutdown()
                    await self.events.stop_worker()
                    self._maintenance_background_started = False
                    self._delivery_worker_started = False
                if self._db_open and not self.db._read_only:
                    self.db.close()
                    self._db_open = False
                    self.db.open(read_only=True)
                    self._db_open = True
                return await self.maintenance_status()
            if not self._db_open:
                raise MaintenanceError("runtime database is not open while fenced")
            if self._delivery_worker_started:
                await self.events.stop_worker()
                self._delivery_worker_started = False
            deadline = time.monotonic() + timeout
            while True:
                state, active = await asyncio.to_thread(
                    self.maintenance.enter_health_only_if_idle, state["generation"], self._active_task_count
                )
                if active == 0:
                    if self._maintenance_background_started:
                        await self.tasks.shutdown()
                        self._maintenance_background_started = False
                    if self._delivery_worker_started:
                        await self.events.stop_worker()
                        self._delivery_worker_started = False
                    if self._db_open:
                        self.db.close()
                        self._db_open = False
                    self.db.open(read_only=True)
                    self._db_open = True
                    self._maintenance_state = state
                    return {
                        **state,
                        "accepting_work": False,
                        "active": 0,
                        "active_tasks": 0,
                        "active_effects": 0,
                        "active_tasks_known": True,
                        "state": "health_only",
                    }
                if time.monotonic() >= deadline:
                    self._maintenance_state = state
                    counts = self._active_counts()
                    return {
                        **state,
                        "accepting_work": False,
                        **counts,
                        "active_tasks_known": True,
                        "state": "drain_timeout",
                    }
                await asyncio.sleep(0.05)
        except Exception:
            with suppress(Exception):
                state = self.maintenance.status()
                self._maintenance_state = state
                if state["mode"] != "health_only":
                    self._maintenance_state = self.maintenance.fail_closed()
            raise

    async def resume_maintenance(self, generation: int) -> dict[str, Any]:
        async with self._maintenance_lock:
            current = self.maintenance.status()
            if current["mode"] != "health_only" or current["generation"] != generation:
                raise MaintenanceFenced("maintenance generation or mode mismatch")
            await asyncio.to_thread(self.maintenance.clear_stale_worker_activity)
            if not self._db_open:
                raise MaintenanceError("application database is unavailable; resume remains fenced")
            active = self._active_counts()
            if active["active"] != 0:
                raise MaintenanceFenced("active work must be zero before resuming")
            if self.db._read_only:
                self.db.close()
                self._db_open = False
            if not self._db_open:
                self.db.open(require_existing=True)
                self._db_open = True
            committed = False
            try:
                with self.maintenance.resume_guard(generation) as complete:
                    await self._start_maintenance_background(
                        cleanup_oauth=True, start_delivery_worker=True, resume_tasks=False
                    )
                    state = complete()
                    committed = True
                await self.import_update_outbox()
                await self.tasks.resume_pending()
                self._maintenance_state = state
            except BaseException as exc:
                if committed and isinstance(exc, (Exception, asyncio.CancelledError)):
                    reason = (
                        "pending_task_resume_cancelled"
                        if isinstance(exc, asyncio.CancelledError)
                        else "pending_task_resume_failed"
                    )
                    return self._post_commit_resume_result(reason)
                await self.tasks.shutdown()
                await self.events.stop_worker()
                self._maintenance_background_started = False
                self._delivery_worker_started = False
                if self._db_open:
                    self.db.close()
                    self._db_open = False
                    with suppress(Exception):
                        self.db.open(read_only=True)
                        self._db_open = True
                raise
            try:
                counts = self._active_counts()
            except Exception:
                return self._post_commit_resume_result("post_commit_status_unavailable")
            return {
                **state,
                "accepting_work": True,
                **counts,
                "active_tasks_known": True,
                "state": "normal",
                "outcome": "committed",
                "manual_recovery_required": False,
            }

    def _post_commit_resume_result(self, reason: str) -> dict[str, Any]:
        """Report the committed fence state; post-commit errors are never rollback claims."""
        try:
            state = self.maintenance.status()
        except Exception:
            state = {"mode": "unknown", "generation": None, "updated_at": None}
        try:
            counts = self._active_counts() if self._db_open else None
        except Exception:
            counts = None
        return {
            **state,
            "accepting_work": state["mode"] == "normal",
            **(counts or {"active": None, "active_tasks": None, "active_effects": None}),
            "active_tasks_known": counts is not None,
            "state": "degraded",
            "outcome": "committed",
            "degraded_reason": reason,
            "manual_recovery_required": True,
        }

    @property
    def uptime_seconds(self) -> float:
        if self._started_monotonic is None:
            return 0.0
        return max(0.0, time.monotonic() - self._started_monotonic)

    def counts(self) -> dict[str, Any]:
        try:
            task_counts = self.tasks.counts()
            return {
                "tasks": {
                    "total": sum(task_counts.values()),
                    "by_status": task_counts,
                },
                "events": {
                    "occurrences": int(self.db.scalar("SELECT COUNT(*) FROM event_occurrences") or 0),
                    "subscriptions_active": int(
                        self.db.scalar("SELECT COUNT(*) FROM subscriptions WHERE active=1") or 0
                    ),
                    "deliveries_pending": int(
                        self.db.scalar("SELECT COUNT(*) FROM webhook_deliveries WHERE status='pending'") or 0
                    ),
                    "deliveries_delivered": int(
                        self.db.scalar("SELECT COUNT(*) FROM webhook_deliveries WHERE status='delivered'") or 0
                    ),
                    "deliveries_abandoned": int(
                        self.db.scalar("SELECT COUNT(*) FROM webhook_deliveries WHERE status='abandoned'") or 0
                    ),
                },
                "agents": {
                    "active": int(
                        self.db.scalar(
                            "SELECT COUNT(*) FROM agent_tasks WHERE status IN ('queued','starting','running')"
                        )
                        or 0
                    ),
                    "terminal": int(
                        self.db.scalar(
                            "SELECT COUNT(*) FROM agent_tasks WHERE status IN "
                            "('completed','failed','cancelled','interrupted')"
                        )
                        or 0
                    ),
                },
            }
        except RuntimeError:
            return {}
