"""Read-only preparation for one source-pinned update candidate.

This module deliberately performs no network, filesystem, subprocess, or
service-management operations. It reports evidence captured for the pinned
source commit and leaves artifact and live-host facts unknown until verified
by a future, separate approval-gated apply service.
"""

from __future__ import annotations

import re
from typing import Any

PINNED_CANDIDATE_SHA = "c00413a50c01d18a495e82ae227bae3f81212faa"
_FULL_SHA = re.compile(r"^[0-9a-f]{40}$")


def prepare_update(commit: str) -> dict[str, Any]:
    """Return a structured, non-mutating update plan for the one pinned SHA."""

    if not isinstance(commit, str) or not _FULL_SHA.fullmatch(commit):
        return {
            "status": "rejected",
            "requested_commit": commit if isinstance(commit, str) else None,
            "reasons": ["commit_must_be_full_40_character_lowercase_sha"],
        }
    if commit != PINNED_CANDIDATE_SHA:
        return {
            "status": "rejected",
            "requested_commit": commit,
            "reasons": ["commit_is_not_in_pinned_candidate_allowlist"],
        }

    return {
        "status": "blocked",
        "ready_to_apply": False,
        "requested_commit": commit,
        "source": {
            "repository": "Beykus-Y/Jarvis-Core",
            "ref_at_pin_time": "DEV",
            "commit": PINNED_CANDIDATE_SHA,
            "pin_match": True,
        },
        "evidence": {
            "verified": {
                "pinned_source_input_matches_allowlist": True,
                "source_ci": {"workflow": "CI", "run_id": 47382319637, "conclusion": "success"},
                "source_schema_migration": {
                    "from": 4,
                    "to": 5,
                    "method": "additive_transactional_migration",
                },
                "fixture_migration_test": True,
                "manual_backup_and_rollback_plan": True,
            },
            "pending": ["build_and_attest_immutable_release_artifact"],
            "unknown": [
                "release_artifact_id",
                "release_artifact_sha256",
                "live_database_schema_and_compatibility",
                "target_backup_presence_and_integrity",
                "target_service_and_worker_state",
            ],
        },
        "database": {
            "source_migration": "v4_to_v5",
            "target_schema": "unknown",
            "backup": "manual_precondition_not_observed",
            "rollback": "restore_paired_v4_database_and_secrets_key_only_before_any_post_cutover_writes",
            "rollback_after_new_writes": "blocked; preserve live data and recover forward",
        },
        "apply": {
            "implemented": False,
            "automatic": False,
            "requires_future_explicit_one_time_approval": True,
            "approval_binding": ["commit", "artifact_sha256"],
        },
        "reasons": [
            "release_artifact_is_not_built_or_attested",
            "live_database_and_backup_are_not_observed_by_this_read_only_tool",
            "approval_gated_apply_service_is_not_implemented",
        ],
        "runbook": "docs/UPDATE-PREPARE.md",
    }
