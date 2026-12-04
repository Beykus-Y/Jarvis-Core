"""Quota cache, single-flight refresh, bounded history, and before/after capture."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Any

from ..config import Settings
from ..db import Database
from ..events import EventService
from ..timeutil import isoformat, parse_iso, utcnow
from .adapters import (
    QuotaAdapter,
    QuotaCollectorError,
    QuotaRateLimited,
    QuotaTimeout,
    QuotaUnavailable,
    QuotaUnsupported,
)
from .codex import CodexQuotaAdapter
from .contract import (
    FRESH,
    RATE_LIMITED,
    STALE,
    UNAUTHORIZED,
    UNAVAILABLE,
    UNSUPPORTED,
    QuotaSnapshot,
    QuotaWindow,
    is_valid_bucket,
    is_valid_correlation,
    is_valid_scope,
)
from .opencode import OpenCodeQuotaAdapter
from .repository import QuotaRepository

logger = logging.getLogger(__name__)

EVENT_NAME = "quota.snapshot"
_SNAPSHOT_FAILURES = frozenset({UNAVAILABLE, UNAUTHORIZED, RATE_LIMITED, UNSUPPORTED})
_STATUS_ORDER = {FRESH: 0, STALE: 1, RATE_LIMITED: 2, UNAUTHORIZED: 3, UNAVAILABLE: 4, UNSUPPORTED: 5}


class QuotaService:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        events: EventService,
        *,
        adapters: list[QuotaAdapter] | None = None,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self.settings = settings
        self.db = db
        self.events = events
        self.clock = clock
        self.repository = QuotaRepository(db, history_limit=settings.quota_history_limit)
        self.adapters: dict[str, QuotaAdapter] = {
            adapter.name: adapter
            for adapter in (
                adapters
                if adapters is not None
                else [
                    CodexQuotaAdapter(
                        enabled=settings.codex_quota_enabled,
                        binary=settings.codex_quota_binary,
                        home=settings.codex_quota_home,
                        scope=settings.codex_quota_scope,
                    ),
                    OpenCodeQuotaAdapter(
                        enabled=settings.quota_opencode_enabled,
                        binary=settings.opencode_binary,
                    ),
                ]
            )
        }
        self._inflight: dict[str, asyncio.Task[list[QuotaSnapshot]]] = {}

    # ------------------------------------------------------------------ public

    async def status(
        self,
        *,
        provider: str | None = None,
        scope: str | None = None,
        bucket: str | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        if provider is not None and not is_valid_bucket(provider):
            raise ValueError("invalid quota provider")
        if scope is not None and not is_valid_scope(scope):
            raise ValueError("invalid quota scope")
        if bucket is not None and not is_valid_bucket(bucket):
            raise ValueError("invalid quota bucket")
        providers = self._providers(provider)
        snapshots: list[QuotaSnapshot] = []
        provider_views: list[dict[str, Any]] = []
        for adapter in providers:
            collected = await self._provider_status(adapter, scope=scope, force=force)
            filtered = _filter_snapshots(collected, scope=scope, bucket=bucket)
            snapshots.extend(filtered)
            provider_views.append(
                {
                    "provider": adapter.name,
                    "enabled": adapter.enabled,
                    "scope": scope or adapter.scope_hint,
                    "status": _combined_status(filtered),
                    "snapshots": len(filtered),
                }
            )
        for snapshot in snapshots:
            for window in snapshot.windows:
                self._emit_snapshot(snapshot, window, None)
        return {
            "generated_at": isoformat(self.clock()),
            "cache_ttl_seconds": self.settings.quota_cache_ttl_seconds,
            "snapshots": [snapshot.as_dict() for snapshot in snapshots],
            "providers": provider_views,
        }

    async def history(
        self,
        *,
        provider: str | None = None,
        scope: str | None = None,
        correlation_id: str | None = None,
        limit: int = 20,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        if provider is not None and not is_valid_bucket(provider):
            raise ValueError("invalid quota provider")
        if scope is not None and not is_valid_scope(scope):
            raise ValueError("invalid quota scope")
        if correlation_id is not None and not is_valid_correlation(correlation_id):
            raise ValueError("invalid correlation id")
        bounded = max(1, min(int(limit), 100))
        snapshots, next_cursor = self.repository.history(
            provider=provider,
            scope=scope,
            correlation_id=correlation_id,
            limit=bounded,
            cursor=cursor,
        )
        return {
            "generated_at": isoformat(self.clock()),
            "snapshots": [snapshot.as_dict() for snapshot in snapshots],
            "next_cursor": next_cursor,
            "history_limit_per_bucket": self.settings.quota_history_limit,
        }

    async def capture(
        self,
        *,
        correlation_id: str,
        phase: str,
        provider: str = "codex",
        scope: str | None = None,
        bucket: str | None = None,
    ) -> dict[str, Any]:
        if not is_valid_correlation(correlation_id):
            raise ValueError("invalid correlation id")
        if phase not in {"before", "after"}:
            raise ValueError("phase must be 'before' or 'after'")
        if not is_valid_bucket(provider):
            raise ValueError("invalid quota provider")
        if scope is not None and not is_valid_scope(scope):
            raise ValueError("invalid quota scope")
        if bucket is not None and not is_valid_bucket(bucket):
            raise ValueError("invalid quota bucket")
        adapters = self._providers(provider)
        snapshots: list[QuotaSnapshot] = []
        for adapter in adapters:
            collected = await self._provider_status(
                adapter,
                scope=scope,
                force=True,
                correlation_id=correlation_id,
                phase=phase,
            )
            snapshots.extend(_filter_snapshots(collected, scope=scope, bucket=bucket))
        deltas = []
        if phase == "after":
            for snapshot in snapshots:
                before = self.repository.find_before(
                    correlation_id=correlation_id,
                    provider=snapshot.provider,
                    scope=snapshot.scope,
                    before_or_at=snapshot.measured_at,
                )
                before_by_key = {
                    (item.subscription, window.bucket_id, window.window_id): (item, window)
                    for item in before
                    for window in item.windows
                }
                for window in snapshot.windows:
                    delta = _delta_for(
                        before_by_key.get((snapshot.subscription, window.bucket_id, window.window_id)),
                        snapshot,
                        window,
                    )
                    deltas.append(delta)
        elif phase == "before":
            for snapshot in snapshots:
                for window in snapshot.windows:
                    deltas.append(
                        {
                            "correlation_id": correlation_id,
                            "phase": phase,
                            "provider": snapshot.provider,
                            "subscription": snapshot.subscription,
                            "scope": snapshot.scope,
                            "bucket": window.bucket_id,
                            "window": window.window_id,
                            "comparable": False,
                            "reason": "before_phase_has_no_delta",
                            "attribution": "scope_delta",
                            "agent_attribution": False,
                        }
                    )
        for snapshot in snapshots:
            for window in snapshot.windows:
                delta = next(
                    (
                        item
                        for item in deltas
                        if item.get("provider") == snapshot.provider
                        and item.get("scope") == snapshot.scope
                        and item.get("bucket") == window.bucket_id
                        and item.get("window") == window.window_id
                    ),
                    None,
                )
                self._emit_snapshot(snapshot, window, delta)
        return {
            "generated_at": isoformat(self.clock()),
            "correlation_id": correlation_id,
            "phase": phase,
            "snapshots": [snapshot.as_dict() for snapshot in snapshots],
            "deltas": deltas,
            "note": "Deltas are scope-level changes, not proof of one agent's consumption.",
        }

    async def close(self) -> None:
        tasks = list(self._inflight.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._inflight.clear()

    # ------------------------------------------------------------- collection

    def _providers(self, provider: str | None) -> list[QuotaAdapter]:
        if provider is not None:
            adapter = self.adapters.get(provider)
            if adapter is None:
                return [_UnknownAdapter(provider)]
            return [adapter]
        return list(self.adapters.values())

    async def _provider_status(
        self,
        adapter: QuotaAdapter,
        *,
        scope: str | None,
        force: bool,
        correlation_id: str | None = None,
        phase: str | None = None,
    ) -> list[QuotaSnapshot]:
        requested_scope = scope or adapter.scope_hint
        if not adapter.enabled:
            return [self._failure_snapshot(adapter.name, requested_scope, UNSUPPORTED, "collector_disabled")]
        snapshots = await self._ensure(
            adapter,
            requested_scope,
            force=force,
            correlation_id=correlation_id,
            phase=phase,
        )
        health = self.repository.get_health(adapter.name, _health_scope(adapter, requested_scope))
        return _decorate(snapshots, health=health, ttl_seconds=self.settings.quota_cache_ttl_seconds, now=self.clock())

    async def _ensure(
        self,
        adapter: QuotaAdapter,
        scope: str | None,
        *,
        force: bool,
        correlation_id: str | None = None,
        phase: str | None = None,
    ) -> list[QuotaSnapshot]:
        key = f"{adapter.name}:{scope or '*'}:{correlation_id or ''}:{phase or ''}"
        existing = self._inflight.get(key)
        if existing is not None and not existing.done():
            return await existing
        if not force:
            cached = self.repository.latest(provider=adapter.name, scope=scope)
            if cached and _is_fresh(cached, self.settings.quota_cache_ttl_seconds, self.clock()):
                return cached
            health = self.repository.get_health(adapter.name, _health_scope(adapter, scope))
            if (
                health
                and health.get("status") == RATE_LIMITED
                and _in_future(health.get("retry_after_until"), self.clock())
            ):
                return cached
        task = asyncio.create_task(
            self._collect(
                adapter,
                scope,
                correlation_id=correlation_id,
                phase=phase,
            )
        )
        self._inflight[key] = task
        try:
            return await task
        finally:
            if self._inflight.get(key) is task:
                self._inflight.pop(key, None)

    async def _collect(
        self,
        adapter: QuotaAdapter,
        scope: str | None,
        *,
        correlation_id: str | None,
        phase: str | None,
    ) -> list[QuotaSnapshot]:
        health_scope = _health_scope(adapter, scope)
        try:
            snapshots = await asyncio.wait_for(
                adapter.collect(scope, self.settings.quota_refresh_timeout_seconds),
                timeout=self.settings.quota_refresh_timeout_seconds + 1,
            )
        except QuotaRateLimited as exc:
            retry = max(self.settings.quota_rate_limit_cooldown_seconds, exc.retry_after_seconds or 0)
            return self._record_failure(adapter, scope, health_scope, exc, retry_after_seconds=retry)
        except (QuotaCollectorError, asyncio.TimeoutError) as exc:
            error = exc if isinstance(exc, QuotaCollectorError) else QuotaTimeout("collector_timeout")
            return self._record_failure(adapter, scope, health_scope, error)
        except Exception:  # noqa: BLE001 - adapter errors must not leak raw payloads
            logger.exception("Quota collector %s failed unexpectedly", adapter.name)
            return self._record_failure(adapter, scope, health_scope, QuotaUnavailable())
        try:
            if correlation_id is not None or phase is not None:
                snapshots = [replace(snapshot, correlation_id=correlation_id, phase=phase) for snapshot in snapshots]
            for snapshot in snapshots:
                self.repository.insert_snapshot(snapshot)
            for snapshot_scope in {snapshot.scope for snapshot in snapshots} | {health_scope}:
                self.repository.set_health(provider=adapter.name, scope=snapshot_scope, status=FRESH, reason=None)
            return snapshots
        except Exception:  # noqa: BLE001 - persistence failures are reported as unavailable
            logger.exception("Quota snapshot persistence failed for %s", adapter.name)
            return self._record_failure(adapter, scope, health_scope, QuotaUnavailable("quota_store_failed"))

    def _record_failure(
        self,
        adapter: QuotaAdapter,
        scope: str | None,
        health_scope: str,
        error: QuotaCollectorError,
        *,
        retry_after_seconds: float | None = None,
    ) -> list[QuotaSnapshot]:
        retry_after_until = None
        if retry_after_seconds:
            retry_after_until = isoformat(self.clock() + timedelta(seconds=retry_after_seconds))
        self.repository.set_health(
            provider=adapter.name,
            scope=health_scope,
            status=error.status,
            reason=error.reason,
            retry_after_until=retry_after_until,
        )
        cached = self.repository.latest(provider=adapter.name, scope=scope)
        if cached:
            return [replace(snapshot, status=STALE, reason=error.reason) for snapshot in cached]
        return [self._failure_snapshot(adapter.name, scope or health_scope, error.status, error.reason)]

    def _failure_snapshot(
        self,
        provider: str,
        scope: str | None,
        status: str,
        reason: str,
    ) -> QuotaSnapshot:
        local_scope = scope if scope and is_valid_scope(scope) else _safe_scope(provider)
        return QuotaSnapshot(
            snapshot_id="qs_" + sha256(f"{provider}|{local_scope}|{status}|{reason}".encode()).hexdigest()[:24],
            provider=provider,
            subscription=None,
            scope=local_scope,
            measured_at=isoformat(self.clock()),
            source=f"{provider}-collector",
            status=status,
            windows=(),
            reason=reason,
        )

    # ---------------------------------------------------------------- events

    def _emit_snapshot(self, snapshot: QuotaSnapshot, window: QuotaWindow, delta: dict[str, Any] | None) -> None:
        event_id = (
            "evt_"
            + sha256(
                f"quota:{snapshot.snapshot_id}:{window.bucket_id}:{window.window_id}:"
                f"{snapshot.phase or ''}:{window.status}".encode()
            ).hexdigest()[:32]
        )
        payload = {
            "snapshot_id": snapshot.snapshot_id,
            "provider": snapshot.provider,
            "subscription": snapshot.subscription,
            "scope": snapshot.scope,
            "bucket": window.bucket_id,
            "window": window.window_id,
            "window_kind": window.window_kind,
            "window_minutes": window.window_minutes,
            "used_percent": window.used_percent,
            "remaining_percent": window.remaining_percent,
            "raw_percent": window.raw_percent,
            "raw_percent_semantics": window.raw_percent_semantics,
            "remaining_absolute": window.remaining_absolute,
            "unit": window.unit,
            "limited": window.limited,
            "resets_at": window.resets_at,
            "measured_at": snapshot.measured_at,
            "source": snapshot.source,
            "status": snapshot.status,
            "correlation_id": snapshot.correlation_id,
            "phase": snapshot.phase,
            "delta": delta,
        }
        self.events.emit_event(EVENT_NAME, payload, event_id=event_id)


class _UnknownAdapter:
    """Read-only placeholder for an unknown provider name."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.enabled = False
        self.scope_hint = None

    async def collect(self, scope: str | None, timeout_seconds: float) -> list[QuotaSnapshot]:
        raise QuotaUnsupported("unknown_provider")


def _safe_scope(provider: str) -> str:
    cleaned = "".join(character for character in provider if character.isalnum() or character in "._:-")
    return f"{cleaned or 'provider'}-unknown"[:128]


def _health_scope(adapter: QuotaAdapter, scope: str | None) -> str:
    return scope or adapter.scope_hint or _safe_scope(adapter.name)


def _in_future(value: str | None, now: datetime) -> bool:
    if not value:
        return False
    try:
        return parse_iso(value) > now
    except ValueError:
        return False


def _is_fresh(snapshots: list[QuotaSnapshot], ttl_seconds: int, now: datetime) -> bool:
    if not snapshots:
        return False
    newest = max(snapshot.measured_at for snapshot in snapshots)
    try:
        measured = parse_iso(newest)
    except ValueError:
        return False
    return (now - measured).total_seconds() <= ttl_seconds


def _decorate(
    snapshots: list[QuotaSnapshot],
    *,
    health: dict[str, Any] | None,
    ttl_seconds: int,
    now: datetime,
) -> list[QuotaSnapshot]:
    health_status = (health or {}).get("status")
    health_reason = (health or {}).get("reason")
    health_updated = (health or {}).get("updated_at")
    decorated: list[QuotaSnapshot] = []
    for snapshot in snapshots:
        try:
            age = (now - parse_iso(snapshot.measured_at)).total_seconds()
        except ValueError:
            age = ttl_seconds + 1
        force_stale = age > ttl_seconds
        failure_after_measurement = False
        if health_status in _SNAPSHOT_FAILURES and health_updated:
            try:
                failure_after_measurement = parse_iso(health_updated) >= parse_iso(snapshot.measured_at)
            except ValueError:
                failure_after_measurement = True
        windows = []
        for window in snapshot.windows:
            status = window.status
            if snapshot.status == FRESH and (force_stale or failure_after_measurement):
                status = STALE
            elif snapshot.status != FRESH:
                status = snapshot.status
            windows.append(replace(window, status=status))
        status = snapshot.status
        reason = snapshot.reason
        if snapshot.status == FRESH and (force_stale or failure_after_measurement):
            status = STALE
            reason = health_reason or "cache_ttl_expired"
        elif snapshot.status != FRESH and not reason:
            reason = health_reason
        decorated.append(replace(snapshot, status=status, reason=reason, windows=tuple(windows)))
    return decorated


def _filter_snapshots(
    snapshots: list[QuotaSnapshot],
    *,
    scope: str | None,
    bucket: str | None,
) -> list[QuotaSnapshot]:
    result = []
    for snapshot in snapshots:
        if scope is not None and snapshot.scope != scope:
            continue
        windows = tuple(window for window in snapshot.windows if bucket is None or window.bucket_id == bucket)
        if bucket is not None and not windows:
            continue
        result.append(replace(snapshot, windows=windows))
    return result


def _combined_status(snapshots: list[QuotaSnapshot]) -> str:
    if not snapshots:
        return UNAVAILABLE
    return max((snapshot.status for snapshot in snapshots), key=lambda value: _STATUS_ORDER.get(value, 99))


def _delta_for(
    before_pair: tuple[QuotaSnapshot, QuotaWindow] | None,
    after: QuotaSnapshot,
    window: QuotaWindow,
) -> dict[str, Any]:
    base = {
        "correlation_id": after.correlation_id,
        "phase": after.phase,
        "provider": after.provider,
        "subscription": after.subscription,
        "scope": after.scope,
        "bucket": window.bucket_id,
        "window": window.window_id,
        "attribution": "scope_delta",
        "agent_attribution": False,
        "comparable": False,
        "reason": None,
        "used_percent_delta": None,
        "remaining_percent_delta": None,
    }
    if before_pair is None:
        base["reason"] = "missing_before_snapshot"
        return base
    before, before_window = before_pair
    if before_window.window_kind != window.window_kind:
        base["reason"] = "window_kind_changed"
        return base
    if before.measured_at >= after.measured_at:
        base["reason"] = "non_monotonic_measurement"
        return base
    if before_window.resets_at != window.resets_at:
        base["reason"] = "reset_or_window_changed"
        return base
    if before_window.resets_at is None:
        base["reason"] = "reset_state_unknown"
        return base
    if before_window.used_percent is None or window.used_percent is None:
        base["reason"] = "incomplete_measurement"
        return base
    base["comparable"] = True
    base["used_percent_delta"] = round(window.used_percent - before_window.used_percent, 3)
    if before_window.remaining_percent is not None and window.remaining_percent is not None:
        base["remaining_percent_delta"] = round(window.remaining_percent - before_window.remaining_percent, 3)
    return base
