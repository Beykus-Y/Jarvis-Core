from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from jsonschema import validate

from jarvis_core.config import Settings
from jarvis_core.db import Database
from jarvis_core.events import EVENTS, EventService
from jarvis_core.quotas.adapters import QuotaRateLimited, QuotaTimeout, QuotaUnauthorized
from jarvis_core.quotas.codex import CodexQuotaAdapter, parse_codex_rate_limits
from jarvis_core.quotas.contract import (
    FRESH,
    QuotaSnapshot,
    window_from_fields,
)
from jarvis_core.quotas.opencode import OpenCodeQuotaAdapter, parse_opencode_usage
from jarvis_core.quotas.service import QuotaService
from jarvis_core.secrets import SecretBox
from jarvis_core.timeutil import isoformat
from jarvis_core.webhooks import WebhookPolicy, WebhookSender


def _snapshot(
    *,
    used: float,
    measured_at: datetime,
    reset_at: str = "2026-12-05T00:00:00.000Z",
    snapshot_id: str = "qs_test",
    scope: str = "codex-local",
) -> QuotaSnapshot:
    return QuotaSnapshot(
        snapshot_id=snapshot_id,
        provider="codex",
        subscription="pro",
        scope=scope,
        measured_at=isoformat(measured_at),
        source="codex-app-server",
        status=FRESH,
        windows=(
            window_from_fields(
                bucket_id="codex",
                window_id="primary",
                window_kind="five_hour",
                window_minutes=300,
                used_percent=used,
                raw_percent=used,
                raw_percent_semantics="used",
                resets_at=reset_at,
            ),
        ),
    )


class FakeAdapter:
    name = "codex"
    enabled = True
    scope_hint = "codex-local"

    def __init__(self, *snapshots: QuotaSnapshot, clock=None) -> None:
        self.snapshots = list(snapshots)
        self.calls = 0
        self.error: Exception | None = None
        self.delay = 0.0
        self.clock = clock

    async def collect(self, scope: str | None, timeout_seconds: float) -> list[QuotaSnapshot]:
        self.calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        if self.clock is not None:
            return [replace(snapshot, measured_at=isoformat(self.clock())) for snapshot in self.snapshots]
        return list(self.snapshots)


class MutableClock:
    def __init__(self, value: datetime) -> None:
        self.value = value

    def __call__(self) -> datetime:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += timedelta(seconds=seconds)


@pytest.fixture
def quota_services(tmp_path: Path):
    settings = Settings(
        data_dir=tmp_path / "state",
        quota_opencode_enabled=False,
        quota_cache_ttl_seconds=60,
        quota_history_limit=10,
        quota_rate_limit_cooldown_seconds=30,
    )
    db = Database(settings.database_path)
    db.open()
    box = SecretBox(settings.secret_key_path)
    box.load()
    events = EventService(
        db,
        box,
        WebhookSender(WebhookPolicy(allow_loopback_http=True), timeout_seconds=1),
        settings,
    )
    yield settings, db, events
    db.close()


def test_codex_multi_bucket_is_not_merged_with_fallback():
    snapshots = parse_codex_rate_limits(
        {
            "rateLimits": {
                "limitId": "compat",
                "primary": {"usedPercent": 99, "windowDurationMins": 15, "resetsAt": 1730947200},
            },
            "rateLimitsByLimitId": {
                "codex": {
                    "limitId": "codex",
                    "planType": "pro",
                    "primary": {"usedPercent": 25, "windowDurationMins": 300, "resetsAt": 1730947200},
                    "secondary": {"usedPercent": 60, "windowDurationMins": 10080, "resetsAt": 1730950800},
                },
                "codex_other": {
                    "limitId": "codex_other",
                    "primary": {"usedPercent": 42, "windowDurationMins": 60, "resetsAt": 1730950800},
                },
            },
        },
        scope="codex-local",
    )
    assert len(snapshots) == 2
    by_bucket = {snapshot.windows[0].bucket_id: snapshot for snapshot in snapshots}
    assert set(by_bucket) == {"codex", "codex_other"}
    codex = by_bucket["codex"]
    assert codex.subscription == "pro"
    assert [window.window_id for window in codex.windows] == ["primary", "secondary"]
    assert codex.windows[0].used_percent == 25
    assert codex.windows[0].remaining_percent == 75
    assert codex.windows[0].window_kind == "five_hour"
    assert codex.windows[1].window_kind == "weekly"
    assert codex.windows[0].resets_at == "2024-11-07T02:40:00.000Z"
    assert by_bucket["codex_other"].windows[0].window_kind == "rolling"


def test_codex_fallback_and_unknown_fields_stay_null():
    snapshots = parse_codex_rate_limits(
        {
            "rateLimits": {
                "limitId": "codex",
                "primary": {"resetsAt": 1730947200},
                "rateLimitReachedType": "workspace",
            }
        },
        scope="codex-local",
    )
    assert len(snapshots) == 1
    window = snapshots[0].windows[0]
    assert window.used_percent is None
    assert window.remaining_percent is None
    assert window.raw_percent is None
    assert window.limited is True
    assert window.window_kind == "unknown"


def test_opencode_spaces_and_raw_percent_semantics_are_separate():
    snapshots = parse_opencode_usage(
        {
            "workspace": {"id": "org_secret_value", "name": "Private workspace"},
            "go": {
                "rolling": {"percent": 10, "limited": False, "resetsAt": 1796398614000},
                "weekly": {"usedPercent": 40, "windowDurationMins": 10080, "resetsAt": 1796398614000},
            },
            "free": {
                "monthly": {"remainingPercent": 10, "windowDurationMins": 43200, "resetsAt": 1796398614000},
            },
            "budgets": [{"amount": 100, "remaining": 5}],
        },
        scope="opencode-local",
    )
    assert {snapshot.subscription for snapshot in snapshots} == {"go", "free"}
    go = next(snapshot for snapshot in snapshots if snapshot.subscription == "go")
    rolling = next(window for window in go.windows if window.window_id == "rolling")
    assert rolling.used_percent is None
    assert rolling.remaining_percent is None
    assert rolling.raw_percent == 10
    assert rolling.raw_percent_semantics == "unknown"
    weekly = next(window for window in go.windows if window.window_id == "weekly")
    assert weekly.used_percent == 40
    assert weekly.window_kind == "weekly"
    assert weekly.resets_at == "2026-12-04T15:36:54.000Z"
    free = next(snapshot for snapshot in snapshots if snapshot.subscription == "free")
    monthly = free.windows[0]
    assert monthly.used_percent == 90
    assert monthly.remaining_percent == 10
    assert monthly.window_kind == "monthly"
    assert "org_secret_value" not in json.dumps([snapshot.as_dict() for snapshot in snapshots])
    assert all("Private workspace" not in json.dumps(snapshot.as_dict()) for snapshot in snapshots)


def _fake_codex_script(path: Path, log_path: Path, payload: dict) -> None:
    script = f"""#!/usr/bin/env python3
import json
import sys

methods = []
for line in sys.stdin:
    message = json.loads(line)
    methods.append(message.get("method"))
    if message.get("method") == "initialize":
        print(json.dumps({{"id": message["id"], "result": {{"userAgent": "fake"}}}}), flush=True)
    elif message.get("method") == "initialized":
        pass
    elif message.get("method") == "account/rateLimits/read":
        with open({str(log_path)!r}, "w", encoding="utf-8") as handle:
            json.dump(methods, handle)
        print(json.dumps({{"id": message["id"], "result": {json.dumps(payload)}}}), flush=True)
        break
    else:
        print(json.dumps({{"id": message.get("id"), "error": {{"code": -32601, "message": "forbidden"}}}}), flush=True)
        break
"""
    path.write_text(script)
    path.chmod(0o755)


@pytest.mark.asyncio
async def test_codex_stdio_handshake_and_only_rate_limit_read(tmp_path: Path):
    home = tmp_path / "codex-home"
    home.mkdir()
    log_path = tmp_path / "methods.json"
    script = tmp_path / "fake-codex"
    _fake_codex_script(
        script,
        log_path,
        {
            "rateLimitsByLimitId": {
                "codex": {
                    "limitId": "codex",
                    "primary": {"usedPercent": 12.5, "windowDurationMins": 300, "resetsAt": 1730947200},
                }
            }
        },
    )
    adapter = CodexQuotaAdapter(enabled=True, binary=str(script), home=home, scope="codex-local")
    snapshots = await adapter.collect(None, 5)
    assert snapshots[0].windows[0].used_percent == 12.5
    assert json.loads(log_path.read_text()) == ["initialize", "initialized", "account/rateLimits/read"]


@pytest.mark.asyncio
async def test_codex_unauthorized_error_is_categorized(tmp_path: Path):
    home = tmp_path / "codex-home"
    home.mkdir()
    log_path = tmp_path / "methods.json"
    script = tmp_path / "fake-codex"
    _fake_codex_script(script, log_path, {"error": {}})
    # Replace the success branch with an explicit auth error.
    script.write_text(
        """#!/usr/bin/env python3
import json, sys
for line in sys.stdin:
    message = json.loads(line)
    if message.get("method") == "initialize":
        print(json.dumps({"id": message["id"], "result": {}}), flush=True)
    elif message.get("method") == "account/rateLimits/read":
        print(json.dumps({"id": message["id"], "error": {"code": -32000, "message": "not logged in"}}), flush=True)
        break
"""
    )
    script.chmod(0o755)
    adapter = CodexQuotaAdapter(enabled=True, binary=str(script), home=home, scope="codex-local")
    with pytest.raises(QuotaUnauthorized):
        await adapter.collect(None, 5)


@pytest.mark.asyncio
async def test_cache_ttl_force_refresh_and_single_flight(quota_services):
    settings, db, events = quota_services
    clock = MutableClock(datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc))
    adapter = FakeAdapter(_snapshot(used=10, measured_at=clock()), clock=clock)
    adapter.delay = 0.02
    service = QuotaService(settings, db, events, adapters=[adapter], clock=clock)

    first = await service.status(provider="codex")
    assert first["snapshots"][0]["status"] == "fresh"
    assert adapter.calls == 1
    await service.status(provider="codex")
    assert adapter.calls == 1

    clock.advance(120)
    await service.status(provider="codex")
    assert adapter.calls == 2

    calls_before = adapter.calls
    results = await asyncio.gather(*[service.status(provider="codex", force=True) for _ in range(5)])
    assert all(result["snapshots"][0]["status"] == "fresh" for result in results)
    assert adapter.calls == calls_before + 1


@pytest.mark.asyncio
async def test_failure_keeps_last_success_as_stale_and_respects_rate_limit(quota_services):
    settings, db, events = quota_services
    clock = MutableClock(datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc))
    adapter = FakeAdapter(_snapshot(used=10, measured_at=clock()), clock=clock)
    service = QuotaService(settings, db, events, adapters=[adapter], clock=clock)
    await service.status(provider="codex")

    adapter.error = QuotaRateLimited(retry_after_seconds=5)
    clock.advance(120)
    failed = await service.status(provider="codex", force=True)
    assert failed["snapshots"][0]["status"] == "stale"
    assert failed["snapshots"][0]["reason"] == "collector_rate_limited"
    calls = adapter.calls
    clock.advance(1)
    cached = await service.status(provider="codex")
    assert cached["snapshots"][0]["status"] == "stale"
    assert adapter.calls == calls

    adapter.error = QuotaUnauthorized()
    clock.advance(120)
    unauthorized = await service.status(provider="codex", force=True)
    assert unauthorized["snapshots"][0]["status"] == "stale"
    assert "not logged in" not in json.dumps(unauthorized)


@pytest.mark.asyncio
async def test_cache_survives_restart_and_timeout_is_unknown(quota_services):
    settings, db, events = quota_services
    clock = MutableClock(datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc))
    first_adapter = FakeAdapter(_snapshot(used=10, measured_at=clock()), clock=clock)
    first = QuotaService(settings, db, events, adapters=[first_adapter], clock=clock)
    await first.status(provider="codex")
    second_adapter = FakeAdapter(_snapshot(used=99, measured_at=clock()), clock=clock)
    second = QuotaService(settings, db, events, adapters=[second_adapter], clock=clock)
    cached = await second.status(provider="codex")
    assert cached["snapshots"][0]["windows"][0]["used_percent"] == 10
    assert second_adapter.calls == 0

    clock.advance(120)
    second_adapter.error = QuotaTimeout()
    failed = await second.status(provider="codex", force=True)
    assert failed["snapshots"][0]["status"] == "stale"
    assert failed["snapshots"][0]["reason"] == "collector_timeout"


@pytest.mark.asyncio
async def test_bounded_history_and_cursor(quota_services):
    settings, db, events = quota_services
    clock = MutableClock(datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc))
    adapter = FakeAdapter(clock=clock)
    service = QuotaService(settings, db, events, adapters=[adapter], clock=clock)
    for index in range(6):
        snapshot = _snapshot(
            used=float(index),
            measured_at=clock(),
            snapshot_id=f"qs_{index}",
        )
        service.repository.insert_snapshot(snapshot)
        clock.advance(10)
    history = await service.history(provider="codex", limit=4)
    assert len(history["snapshots"]) == 4
    assert history["next_cursor"]
    second = await service.history(provider="codex", limit=4, cursor=history["next_cursor"])
    assert second["snapshots"]
    assert not (
        {item["snapshot_id"] for item in history["snapshots"]} & {item["snapshot_id"] for item in second["snapshots"]}
    )


@pytest.mark.asyncio
async def test_before_after_delta_is_scope_level_and_reset_aware(quota_services):
    settings, db, events = quota_services
    clock = MutableClock(datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc))
    adapter = FakeAdapter(clock=clock)
    service = QuotaService(settings, db, events, adapters=[adapter], clock=clock)

    adapter.snapshots = [_snapshot(used=10, measured_at=clock(), snapshot_id="qs_before")]
    before = await service.capture(correlation_id="run-1", phase="before", provider="codex")
    assert before["deltas"][0]["reason"] == "before_phase_has_no_delta"
    assert before["deltas"][0]["agent_attribution"] is False

    clock.advance(10)
    adapter.snapshots = [_snapshot(used=25, measured_at=clock(), snapshot_id="qs_after")]
    after = await service.capture(correlation_id="run-1", phase="after", provider="codex")
    delta = after["deltas"][0]
    assert delta["comparable"] is True
    assert delta["used_percent_delta"] == 15
    assert delta["attribution"] == "scope_delta"
    assert delta["agent_attribution"] is False

    clock.advance(10)
    adapter.snapshots = [
        _snapshot(
            used=20,
            measured_at=clock(),
            snapshot_id="qs_after_reset",
            reset_at="2026-12-06T00:00:00.000Z",
        )
    ]
    reset = await service.capture(correlation_id="run-2", phase="after", provider="codex")
    assert reset["deltas"][0]["comparable"] is False
    assert reset["deltas"][0]["reason"] == "missing_before_snapshot"

    clock.advance(10)
    adapter.snapshots = [
        _snapshot(
            used=20,
            measured_at=clock(),
            snapshot_id="qs_after_reset_2",
            reset_at="2026-12-06T00:00:00.000Z",
        )
    ]
    before_reset = await service.capture(correlation_id="run-2", phase="before", provider="codex")
    assert before_reset["deltas"][0]["reason"] == "before_phase_has_no_delta"
    clock.advance(10)
    adapter.snapshots = [
        _snapshot(
            used=30,
            measured_at=clock(),
            snapshot_id="qs_after_reset_3",
            reset_at="2026-12-07T00:00:00.000Z",
        )
    ]
    reset2 = await service.capture(correlation_id="run-2", phase="after", provider="codex")
    assert reset2["deltas"][0]["comparable"] is False
    assert reset2["deltas"][0]["reason"] == "reset_or_window_changed"


@pytest.mark.asyncio
async def test_quota_event_is_stable_deduplicated_and_sanitized(quota_services):
    settings, db, events = quota_services
    clock = MutableClock(datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc))
    adapter = FakeAdapter(_snapshot(used=10, measured_at=clock(), snapshot_id="qs_event"), clock=clock)
    service = QuotaService(settings, db, events, adapters=[adapter], clock=clock)
    result = await service.capture(correlation_id="run-event", phase="after", provider="codex")
    snapshot = service.repository.latest(provider="codex")[0]
    for _ in range(2):
        service._emit_snapshot(snapshot, snapshot.windows[0], result["deltas"][0])
    rows = db.fetchall("SELECT event_id, data_json FROM event_occurrences WHERE name='quota.snapshot'")
    assert len(rows) == 1
    payload = json.loads(rows[0]["data_json"])
    definition = next(event for event in EVENTS if event.name == "quota.snapshot")
    validate(payload, definition.payload_schema)
    assert payload["correlation_id"] == "run-event"
    assert payload["delta"]["agent_attribution"] is False
    assert "org_secret_value" not in rows[0]["data_json"]
    assert "Private workspace" not in rows[0]["data_json"]


def test_opencode_adapter_uses_fake_probe(quota_services):
    settings, _db, _events = quota_services

    async def probe(_timeout: float) -> dict:
        return {
            "data": {
                "workspace": {"id": "org_secret"},
                "go": {"rolling": {"percent": 10, "resetsAt": 1796398614000}},
            }
        }

    adapter = OpenCodeQuotaAdapter(enabled=True, probe=probe)

    async def run() -> list[QuotaSnapshot]:
        return await adapter.collect(None, 5)

    snapshots = asyncio.run(run())
    assert snapshots[0].provider == "opencode"
    assert snapshots[0].windows[0].raw_percent_semantics == "unknown"
    assert snapshots[0].windows[0].used_percent is None


def test_unknown_provider_is_unsupported(quota_services):
    settings, db, events = quota_services
    service = QuotaService(settings, db, events, adapters=[])

    async def run():
        return await service.status(provider="nope")

    result = asyncio.run(run())
    assert result["snapshots"][0]["status"] == "unsupported"
    assert result["providers"][0]["provider"] == "nope"
