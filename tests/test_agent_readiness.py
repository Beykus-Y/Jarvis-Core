from __future__ import annotations

from jarvis_core.agents.readiness import freshness


def test_freshness_keeps_missing_heartbeat_unknown():
    assert freshness(None, 30)["status"] == "unknown"


def test_freshness_marks_stale_heartbeat():
    assert freshness("2000-01-01T00:00:00Z", 30)["status"] == "stale"


def test_malformed_heartbeat_is_unknown():
    assert freshness("not-a-time", 30)["status"] == "unknown"
