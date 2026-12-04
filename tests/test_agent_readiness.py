from __future__ import annotations

from pathlib import Path

import jarvis_core.agents.readiness as readiness
from jarvis_core.agents.readiness import freshness


def test_freshness_keeps_missing_heartbeat_unknown():
    assert freshness(None, 30)["status"] == "unknown"


def test_freshness_marks_stale_heartbeat():
    assert freshness("2000-01-01T00:00:00Z", 30)["status"] == "stale"


def test_malformed_heartbeat_is_unknown():
    assert freshness("not-a-time", 30)["status"] == "unknown"


def test_unavailable_cgroup_and_disk_remain_unknown(monkeypatch):
    def unavailable(*_args, **_kwargs):
        raise OSError("unavailable")

    monkeypatch.setattr(readiness.os, "statvfs", unavailable)
    monkeypatch.setattr(Path, "read_text", unavailable)
    evidence = readiness.resource_evidence(None)
    assert evidence["disk"]["used_bytes"] is None
    assert evidence["disk"]["available_bytes"] is None
    assert evidence["cpu"]["observed_usage_usec"] is None
    assert evidence["memory"]["observed_bytes"] is None
