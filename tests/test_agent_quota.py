from __future__ import annotations

import json

from jarvis_core.agents.quota import (
    normalize_snapshot,
    pair_attribution,
    snapshot_from_limits,
    unknown_snapshot,
    window_reset_detected,
)

RESET_MS = 1796398614000
RAW = {
    "workspace": {
        "id": "raw-workspace-id",
        "name": "Private Workspace",
        "usageURL": "https://private.invalid/workspace",
        "token": "sup3r-secret-token",
    },
    "go": {
        "rolling": {"percent": 10, "limited": False, "resetsAt": RESET_MS},
        "weekly": {"percent": 25.5, "limited": True, "resetsAt": "2026-12-10T00:00:00Z"},
        "monthly": {"percent": 0, "limited": False, "resetsAt": RESET_MS + 86_400_000},
    },
    "budgets": [{"secret": "do-not-publish"}],
}


def test_three_go_windows_keep_raw_and_report_verified_used_and_remaining():
    snapshot = snapshot_from_limits(
        RAW,
        provider="opencode-go",
        subscription="OpenCode Go",
        measured_at="2026-12-04T12:00:00Z",
    )

    assert snapshot["measured_at"] == "2026-12-04T12:00:00.000Z"
    assert snapshot["scope"] == "workspace"
    assert set(snapshot["windows"]) == {"rolling_5h", "weekly", "monthly"}
    assert snapshot["windows"]["rolling_5h"]["percent"] == 10
    assert snapshot["windows"]["rolling_5h"]["percent_semantics"] == "used"
    assert snapshot["windows"]["rolling_5h"]["used_percent"] == 10
    assert snapshot["windows"]["rolling_5h"]["remaining_percent"] == 90
    assert snapshot["windows"]["rolling_5h"]["measured_at"] == "2026-12-04T12:00:00.000Z"
    assert snapshot["windows"]["rolling_5h"]["limited"] is False
    assert snapshot["windows"]["rolling_5h"]["resets_at"] == "2026-12-04T15:36:54.000Z"
    assert snapshot["windows"]["weekly"]["percent"] == 25.5
    assert snapshot["windows"]["weekly"]["limited"] is True
    assert snapshot["windows"]["weekly"]["remaining_percent"] == 74.5
    assert snapshot["windows"]["monthly"]["remaining_percent"] == 100
    assert snapshot["windows"]["monthly"]["percent"] == 0
    assert snapshot["attribution"] == {
        "scope": "workspace",
        "shared": True,
        "personal": False,
        "status": "not_attributable",
        "reasons": ["workspace_shared_quota"],
    }


def test_missing_windows_are_null_and_unknown_not_zero():
    snapshot = snapshot_from_limits(
        {"workspace": {"id": "raw-workspace-id"}},
        provider="opencode-go",
        subscription="OpenCode Go",
        measured_at="2026-12-04T12:00:00Z",
    )

    assert snapshot["status"] == "unknown"
    for window in snapshot["windows"].values():
        assert window["status"] == "unknown"
        assert window["percent"] is None
        assert window["used_percent"] is None
        assert window["remaining_percent"] is None
        assert window["measured_at"] is None
        assert window["limited"] is None
        assert window["resets_at"] is None


def test_timeout_and_interrupted_snapshots_are_explicit():
    timeout = snapshot_from_limits(
        None,
        provider="opencode-go",
        subscription="OpenCode Go",
        measured_at="2026-12-04T12:00:00Z",
        status="timeout",
    )
    interrupted = unknown_snapshot(
        provider="opencode-go",
        subscription="OpenCode Go",
        status="interrupted",
    )

    assert timeout["status"] == "timeout"
    assert timeout["measured_at"] is not None
    assert interrupted["status"] == "interrupted"
    assert interrupted["measured_at"] is None
    assert all(window["percent"] is None for window in interrupted["windows"].values())


def test_free_and_go_share_contract_without_cross_provider_values():
    free = snapshot_from_limits(
        RAW,
        provider="opencode",
        subscription="OpenCode Personal",
        measured_at="2026-12-04T12:00:00Z",
    )
    go = snapshot_from_limits(
        RAW,
        provider="opencode-go",
        subscription="OpenCode Go",
        measured_at="2026-12-04T12:00:00Z",
    )

    assert free["provider"] == "opencode"
    assert free["subscription"] == "OpenCode Personal"
    assert free["status"] == "not_applicable"
    assert all(window["status"] == "not_applicable" for window in free["windows"].values())
    assert all(window["percent"] is None and window["limited"] is None for window in free["windows"].values())
    assert go["provider"] == "opencode-go"
    assert go["subscription"] == "OpenCode Go"
    assert go["windows"]["rolling_5h"]["percent"] == 10
    assert set(free["windows"]) == set(go["windows"]) == {"rolling_5h", "weekly", "monthly"}

    # A normalized Go snapshot from worker/persisted data must also be filtered
    # against the control-owned Free task identity at publication time.
    modern_free = normalize_snapshot(
        go,
        provider="opencode",
        subscription="OpenCode Personal",
    )
    assert modern_free["status"] == "not_applicable"
    assert all(window["percent"] is None and window["limited"] is None for window in modern_free["windows"].values())


def test_normalization_drops_raw_workspace_and_unknown_keys():
    raw = json.dumps(RAW)
    assert "raw-workspace-id" in raw
    snapshot = snapshot_from_limits(
        RAW,
        provider="opencode-go",
        subscription="OpenCode Go",
        measured_at="2026-12-04T12:00:00Z",
    )
    rendered = json.dumps(snapshot)

    assert "raw-workspace-id" not in rendered
    assert "Private Workspace" not in rendered
    assert "https://private.invalid" not in rendered
    assert "sup3r-secret-token" not in rendered
    assert "do-not-publish" not in rendered
    assert "budgets" not in rendered


def test_normalize_snapshot_ignores_untrusted_extra_fields():
    snapshot = normalize_snapshot(
        {
            "measured_at": "2026-12-04T12:00:00Z",
            "status": "observed",
            "provider": "attacker",
            "workspace": {"id": "raw-workspace-id"},
            "windows": {
                "rolling_5h": {
                    "status": "observed",
                    "percent": 10,
                    "percent_semantics": "used",
                    "limited": False,
                    "resets_at": RESET_MS,
                    "source_window": "rolling",
                    "raw": "drop-me",
                }
            },
        },
        provider="opencode-go",
        subscription="OpenCode Go",
    )

    assert snapshot["provider"] == "opencode-go"
    assert snapshot["subscription"] == "OpenCode Go"
    assert snapshot["windows"]["rolling_5h"]["percent"] == 10
    assert snapshot["windows"]["rolling_5h"]["percent_semantics"] == "used"
    assert "workspace" not in snapshot
    assert "raw" not in snapshot["windows"]["rolling_5h"]


def test_malformed_worker_snapshot_fields_fail_soft_and_unknown_rate_status_stays_unknown():
    snapshot = normalize_snapshot(
        {
            "status": {"unexpected": "mapping"},
            "measured_at": [],
            "windows": {
                "rolling_5h": {
                    "status": ["observed"],
                    "percent_semantics": {"used": True},
                    "percent": "10",
                    "limited": "false",
                    "resets_at": {"time": 1},
                }
            },
        },
        provider="opencode-go",
        subscription="OpenCode Go",
        default_status={"bad": "default"},
    )

    assert snapshot["status"] == "unknown"
    rolling = snapshot["windows"]["rolling_5h"]
    assert rolling["status"] == "unknown"
    assert rolling["percent_semantics"] == "unknown"
    assert rolling["percent"] is None
    assert rolling["limited"] is None
    assert rolling["resets_at"] is None

    unknown_rate = snapshot_from_limits(
        {"go": {"rolling": {"status": "future-status"}}},
        provider="opencode-go",
        subscription="OpenCode Go",
        measured_at="2026-12-04T12:00:00Z",
    )
    limited_rate = snapshot_from_limits(
        {"go": {"rolling": {"status": "rate-limited"}}},
        provider="opencode-go",
        subscription="OpenCode Go",
        measured_at="2026-12-04T12:00:00Z",
    )
    assert unknown_rate["windows"]["rolling_5h"]["limited"] is None
    assert limited_rate["windows"]["rolling_5h"]["limited"] is True


def test_attribution_is_never_personal_even_without_known_overlap():
    before = snapshot_from_limits(
        RAW,
        provider="opencode-go",
        subscription="OpenCode Go",
        measured_at="2026-12-04T12:00:00Z",
    )
    after = snapshot_from_limits(
        {
            "go": {
                "rolling": {"percent": 15, "limited": False, "resetsAt": RESET_MS},
                "weekly": {"percent": 30, "limited": True, "resetsAt": "2026-12-10T00:00:00Z"},
                "monthly": {"percent": 2, "limited": False, "resetsAt": RESET_MS + 86_400_000},
            }
        },
        provider="opencode-go",
        subscription="OpenCode Go",
        measured_at="2026-12-04T12:10:00Z",
    )

    attribution = pair_attribution(before, after, local_overlap=False)

    assert attribution["personal"] is False
    assert attribution["status"] == "not_attributable"
    assert "local_overlap_not_ruled_out" in attribution["reasons"]
    assert "shared_delta_not_personal" in attribution["reasons"]


def test_reset_or_drop_marks_delta_non_attributable():
    before = snapshot_from_limits(
        RAW,
        provider="opencode-go",
        subscription="OpenCode Go",
        measured_at="2026-12-04T12:00:00Z",
    )
    after = snapshot_from_limits(
        {
            "go": {
                "rolling": {"percent": 1, "limited": False, "resetsAt": RESET_MS + 18_000_000},
                "weekly": {"percent": 25.5, "limited": True, "resetsAt": "2026-12-10T00:00:00Z"},
                "monthly": {"percent": 0, "limited": False, "resetsAt": RESET_MS + 86_400_000},
            }
        },
        provider="opencode-go",
        subscription="OpenCode Go",
        measured_at="2026-12-04T12:10:00Z",
    )

    assert window_reset_detected(before, after) is True
    attribution = pair_attribution(before, after, local_overlap=True)
    assert "window_reset_or_unknown" in attribution["reasons"]
    assert "local_task_overlap" in attribution["reasons"]
    assert attribution["personal"] is False


def test_only_verified_go_envelopes_get_normalized_percent_and_bounds_fail_soft():
    meter = {"percent": 100, "status": "rate-limited", "resetsAt": RESET_MS}
    common = {"provider": "opencode-go", "subscription": "OpenCode Go", "measured_at": None}
    direct = snapshot_from_limits({"usage": {"rolling": meter}}, **common)["windows"]["rolling_5h"]
    assert direct["used_percent"] == 100
    assert direct["remaining_percent"] == 0
    assert direct["limited"] is True
    assert direct["measured_at"] is None

    legacy = snapshot_from_limits({"rolling": meter}, **common)["windows"]["rolling_5h"]
    assert legacy["percent"] == 100
    assert legacy["percent_semantics"] == "unknown"
    assert legacy["used_percent"] is None and legacy["remaining_percent"] is None

    for raw_percent in (-1, 101, 10**400, True, float("nan")):
        invalid = snapshot_from_limits({"go": {"rolling": {"percent": raw_percent, "resetsAt": 10**400}}}, **common)[
            "windows"
        ]["rolling_5h"]
        assert invalid["used_percent"] is None and invalid["remaining_percent"] is None
        assert invalid["resets_at"] is None


def test_normalized_snapshot_recalculates_derived_fields_and_unknown_drop_is_not_reset():
    common = {"provider": "opencode-go", "subscription": "OpenCode Go"}
    old = {"status": "observed", "percent": 30, "percent_semantics": "unknown", "remaining_percent": 100}
    new = {**old, "percent": 20}
    before = normalize_snapshot({"windows": {"rolling_5h": old}}, **common)
    after = normalize_snapshot({"windows": {"rolling_5h": new}}, **common)
    assert before["windows"]["rolling_5h"]["remaining_percent"] is None
    assert window_reset_detected(before, after) is False

    verified = {**old, "percent_semantics": "remaining", "used_percent": 99, "measured_at": "2020-01-01T00:00:00Z"}
    snapshot = normalize_snapshot(
        {"windows": {"rolling_5h": verified}, "measured_at": "2026-12-04T12:00:00Z"}, **common
    )
    rolling = snapshot["windows"]["rolling_5h"]
    assert rolling["remaining_percent"] == 30
    assert rolling["used_percent"] == 70
    assert rolling["measured_at"] == "2026-12-04T12:00:00.000Z"
