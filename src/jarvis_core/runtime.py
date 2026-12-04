"""Process-wide runtime wiring for persistence and background work."""

from __future__ import annotations

import logging
import time
from typing import Any

from .agents.service import AgentControlService
from .auth import SQLiteOAuthProvider, create_oauth_provider
from .config import Settings
from .db import Database
from .events import PRINCIPAL_LOCAL, EventService
from .quotas import QuotaService
from .secrets import SecretBox
from .tasks import TaskService
from .webhooks import WebhookPolicy, WebhookSender

logger = logging.getLogger(__name__)


class JarvisRuntime:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.db = Database(settings.database_path)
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
        )
        self.tasks = TaskService(self.db, self.events, settings)
        self.agents = AgentControlService(settings, self.db, self.events)
        self.quotas = QuotaService(settings, self.db, self.events)
        self._started = False
        self._started_monotonic: float | None = None

    async def start(self) -> None:
        if self._started:
            return
        self.db.open()
        self.secret_box.load()
        if self.oauth_provider is not None:
            self.oauth_provider.cleanup_expired()
        await self.events.start_worker()
        await self.tasks.resume_pending()
        self._started = True
        self._started_monotonic = time.monotonic()
        logger.info("Jarvis Core runtime started")

    async def stop(self) -> None:
        if not self._started:
            return
        await self.quotas.close()
        await self.tasks.shutdown()
        await self.events.stop_worker()
        self.db.close()
        self._started = False
        self._started_monotonic = None
        logger.info("Jarvis Core runtime stopped")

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
