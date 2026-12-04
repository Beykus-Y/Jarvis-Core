from __future__ import annotations

import json

from jarvis_core import update_plan

COMMIT = "a" * 40


def _manifest(candidate: dict) -> bytes:
    return json.dumps(
        {
            "schema_version": 1,
            "repository": "Beykus-Y/Jarvis-Core",
            "candidates": [candidate],
        }
    ).encode()


def test_valid_manifest_declarations_are_not_reported_as_verified(monkeypatch):
    raw = _manifest(
        {
            "commit": COMMIT,
            "artifact": {"id": "jarvis-core-rc3", "sha256": "b" * 64},
            "attestations": {
                "artifact": "declared",
                "ci": {"run_id": 123, "conclusion": "success"},
                "schema_migration": {"from": 4, "to": 5, "fixture_result": "passed"},
                "backup_rollback_plan": "documented",
            },
        }
    )
    monkeypatch.setattr(update_plan, "_read_manifest", lambda: ("present", raw))

    plan = update_plan.prepare_update(COMMIT)

    assert plan["status"] == "blocked"
    assert plan["ready_to_apply"] is False
    assert plan["declared"]["artifact_id"] == "jarvis-core-rc3"
    assert plan["declared"]["artifact_sha256"] == "b" * 64
    assert plan["declared"]["attestations"]["ci_run_id"] == 123
    assert plan["verified"]["ci"] == "not_independently_verified"
    assert plan["verified"]["artifact_integrity"] == "not_independently_verified"
    assert plan["verified"]["backup_presence"] == "not_observed"
    assert plan["manifest"]["declarations_are_live_verified_facts"] is False
    assert plan["apply"] == {"implemented": False, "automatic": False}


def test_missing_manifest_and_attestations_are_explicit(monkeypatch):
    monkeypatch.setattr(update_plan, "_read_manifest", lambda: ("missing", None))
    missing = update_plan.prepare_update(COMMIT)
    assert missing["manifest"]["state"] == "missing"
    assert missing["reasons"] == ["release_manifest_missing"]
    assert missing["verified"]["ci"] == "not_performed"
    assert "exact_ci_result" in missing["unknown"]

    raw = _manifest({"commit": COMMIT})
    monkeypatch.setattr(update_plan, "_read_manifest", lambda: ("present", raw))
    no_attestations = update_plan.prepare_update(COMMIT)
    assert "artifact_attestation_missing" in no_attestations["pending"]
    assert "ci_attestation_missing" in no_attestations["pending"]
    assert "schema_migration_attestation_missing" in no_attestations["pending"]
    assert "backup_rollback_plan_missing" in no_attestations["pending"]


def test_malformed_manifest_is_blocked_and_unpinned_sha_rejected(monkeypatch):
    monkeypatch.setattr(update_plan, "_read_manifest", lambda: ("present", b"not json"))
    malformed = update_plan.prepare_update(COMMIT)
    assert malformed["manifest"]["state"] == "invalid"
    assert malformed["reasons"] == ["release_manifest_invalid"]

    monkeypatch.setattr(update_plan, "_read_manifest", lambda: ("present", _manifest({"commit": COMMIT})))
    assert update_plan.prepare_update("c" * 40)["status"] == "rejected"
    assert update_plan.prepare_update("DEV")["status"] == "rejected"
    assert update_plan.prepare_update(None)["status"] == "rejected"


def test_manifest_is_bounded_and_rejects_unsafe_declarations(monkeypatch):
    monkeypatch.setattr(update_plan, "_read_manifest", lambda: ("invalid", None))
    oversized = update_plan.prepare_update(COMMIT)
    assert oversized["manifest"]["state"] == "invalid"

    bad = _manifest({"commit": COMMIT, "artifact": {"id": "https://invalid.example/thing"}})
    assert update_plan._parse_manifest(bad) is None
