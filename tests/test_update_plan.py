from __future__ import annotations

from jarvis_core.update_plan import PINNED_CANDIDATE_SHA, prepare_update


def test_prepare_update_reports_pinned_source_and_unverified_artifact():
    plan = prepare_update(PINNED_CANDIDATE_SHA)

    assert plan["status"] == "blocked"
    assert plan["ready_to_apply"] is False
    assert plan["source"]["pin_match"] is True
    assert plan["source"]["commit"] == PINNED_CANDIDATE_SHA
    assert plan["evidence"]["verified"]["source_ci"] == {
        "workflow": "CI",
        "run_id": 47382319637,
        "conclusion": "success",
    }
    assert plan["evidence"]["verified"]["pinned_source_input_matches_allowlist"] is True
    assert plan["evidence"]["pending"] == ["build_and_attest_immutable_release_artifact"]
    assert "release_artifact_sha256" in plan["evidence"]["unknown"]
    assert plan["database"]["source_migration"] == "v4_to_v5"
    assert plan["database"]["rollback_after_new_writes"].startswith("blocked")
    assert plan["apply"]["implemented"] is False
    assert plan["apply"]["automatic"] is False


def test_prepare_update_rejects_non_full_or_unpinned_commits():
    assert prepare_update("DEV")["status"] == "rejected"
    assert prepare_update("c00413a")["reasons"] == ["commit_must_be_full_40_character_lowercase_sha"]
    assert prepare_update("a" * 40)["reasons"] == ["commit_is_not_in_pinned_candidate_allowlist"]
    assert prepare_update(None)["status"] == "rejected"
