from __future__ import annotations

import json

from jarvis_core import update_plan

COMMIT = "a" * 40


def _manifest(commit: str = COMMIT, **overrides) -> bytes:
    document = {
        "schema_version": 1,
        "repository": "Beykus-Y/Jarvis-Core",
        "commit": commit,
        "artifact": {"id": "jarvis_core-0.3.0-py3-none-any.whl", "sha256": "b" * 64},
        "attestations": {
            "ci": {"run_id": 123, "conclusion": "success"},
            "schema_migration": {"from": 4, "to": 5, "fixture_result": "passed"},
            "backup_rollback_plan": "documented",
        },
    }
    document.update(overrides)
    return json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def test_flat_manifest_declarations_are_not_reported_as_verified(monkeypatch):
    raw = _manifest()
    monkeypatch.setattr(update_plan, "_read_manifest", lambda: ("present", raw))
    plan = update_plan.prepare_update(COMMIT)
    assert plan["status"] == "blocked"
    assert plan["ready_to_apply"] is False
    assert plan["declared"]["artifact_id"].endswith(".whl")
    assert plan["declared"]["artifact_sha256"] == "b" * 64
    assert plan["declared"]["attestations"]["ci_run_id"] == 123
    assert plan["verified"]["ci"] == "not_independently_verified"
    assert plan["verified"]["artifact_integrity"] == "not_independently_verified"
    assert plan["manifest"]["declarations_are_live_verified_facts"] is False
    assert plan["apply"] == {"implemented": False, "automatic": False}


def test_missing_invalid_and_mismatched_manifests_fail_closed(monkeypatch):
    monkeypatch.setattr(update_plan, "_read_manifest", lambda: ("missing", None))
    missing = update_plan.prepare_update(COMMIT)
    assert missing["manifest"]["state"] == "missing"
    assert missing["verified"]["ci"] == "not_performed"
    monkeypatch.setattr(update_plan, "_read_manifest", lambda: ("present", b"not json"))
    assert update_plan.prepare_update(COMMIT)["status"] == "blocked"
    monkeypatch.setattr(update_plan, "_read_manifest", lambda: ("present", _manifest("c" * 40)))
    assert update_plan.prepare_update(COMMIT)["status"] == "rejected"


def test_manifest_requires_exact_flat_schema_and_safe_types():
    assert update_plan._parse_manifest(_manifest()) is not None
    assert update_plan._parse_manifest(_manifest(candidates=[])) is None
    doc = json.loads(_manifest())
    doc["artifact"]["id"] = "https://bad.invalid/x"
    assert update_plan._parse_manifest(json.dumps(doc).encode()) is None
    doc = json.loads(_manifest())
    doc["attestations"]["ci"]["run_id"] = True
    assert update_plan._parse_manifest(json.dumps(doc).encode()) is None


def test_noncanonical_json_is_rejected():
    doc = json.loads(_manifest())
    raw = json.dumps(doc).encode()
    assert update_plan._parse_manifest(raw) is None


def test_unpinned_sha_and_oversized_manifest_are_rejected(monkeypatch):
    assert update_plan.prepare_update("DEV")["status"] == "rejected"
    monkeypatch.setattr(update_plan, "_read_manifest", lambda: ("invalid", None))
    assert update_plan.prepare_update(COMMIT)["manifest"]["state"] == "invalid"
