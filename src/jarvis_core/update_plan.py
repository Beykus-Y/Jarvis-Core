"""Read-only preparation for source-pinned update candidates.

The only input data is a small manifest packaged beside this module by the
release build. No caller-supplied path, network, subprocess, or host state is
used. Manifest fields are developer declarations and are never treated as
independently verified attestations.
"""

from __future__ import annotations

import hashlib
import importlib.resources
import json
import re
from typing import Any

PINNED_REPOSITORY = "Beykus-Y/Jarvis-Core"
MAX_MANIFEST_BYTES = 16 * 1024
MAX_CANDIDATES = 8
_FULL_SHA = re.compile(r"^[0-9a-f]{40}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_SAFE_ID = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


def _read_manifest() -> tuple[str, bytes | None]:
    """Read only the fixed package resource, with a strict size bound."""

    resource = importlib.resources.files("jarvis_core").joinpath("release_manifest.json")
    try:
        with resource.open("rb") as stream:
            raw = stream.read(MAX_MANIFEST_BYTES + 1)
    except FileNotFoundError:
        return "missing", None
    except OSError:
        return "unavailable", None
    if len(raw) > MAX_MANIFEST_BYTES:
        return "invalid", None
    return "present", raw


def _parse_manifest(raw: bytes) -> dict[str, Any] | None:
    try:
        document = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(document, dict) or document.get("schema_version") != 1:
        return None
    if document.get("repository") != PINNED_REPOSITORY:
        return None
    candidates = document.get("candidates")
    if not isinstance(candidates, list) or len(candidates) > MAX_CANDIDATES:
        return None

    seen: set[str] = set()
    normalized: list[dict[str, Any]] = []
    for item in candidates:
        if not isinstance(item, dict):
            return None
        commit = item.get("commit")
        if not isinstance(commit, str) or not _FULL_SHA.fullmatch(commit) or commit in seen:
            return None
        seen.add(commit)

        artifact = item.get("artifact", {})
        if not isinstance(artifact, dict):
            return None
        artifact_id = artifact.get("id")
        artifact_sha256 = artifact.get("sha256")
        if artifact_id is not None and (not isinstance(artifact_id, str) or not _SAFE_ID.fullmatch(artifact_id)):
            return None
        if artifact_sha256 is not None and (
            not isinstance(artifact_sha256, str) or not _SHA256.fullmatch(artifact_sha256)
        ):
            return None

        attestations = item.get("attestations", {})
        if not isinstance(attestations, dict):
            return None
        artifact_attestation = attestations.get("artifact", "missing")
        if not isinstance(artifact_attestation, str) or artifact_attestation not in {"missing", "declared"}:
            return None
        ci = attestations.get("ci", {})
        if not isinstance(ci, dict):
            return None
        run_id = ci.get("run_id")
        conclusion = ci.get("conclusion")
        if run_id is not None and (isinstance(run_id, bool) or not isinstance(run_id, int) or run_id <= 0):
            return None
        if conclusion is not None and (
            not isinstance(conclusion, str) or conclusion not in {"success", "failure", "cancelled", "unknown"}
        ):
            return None
        migration = attestations.get("schema_migration", {})
        if not isinstance(migration, dict):
            return None
        migration_from = migration.get("from")
        migration_to = migration.get("to")
        fixture_result = migration.get("fixture_result")
        for version in (migration_from, migration_to):
            if version is not None and (isinstance(version, bool) or not isinstance(version, int) or version < 0):
                return None
        if fixture_result is not None and (
            not isinstance(fixture_result, str) or fixture_result not in {"passed", "failed", "unknown"}
        ):
            return None
        backup_plan = attestations.get("backup_rollback_plan")
        if backup_plan is not None and (
            not isinstance(backup_plan, str) or backup_plan not in {"documented", "missing"}
        ):
            return None

        normalized.append(
            {
                "commit": commit,
                "artifact_id": artifact_id,
                "artifact_sha256": artifact_sha256,
                "attestations": {
                    "artifact_attestation": artifact_attestation,
                    "ci_run_id": run_id,
                    "ci_conclusion": conclusion,
                    "schema_from": migration_from,
                    "schema_to": migration_to,
                    "fixture_result": fixture_result,
                    "backup_rollback_plan": backup_plan,
                },
            }
        )
    return {"repository": PINNED_REPOSITORY, "candidates": normalized}


def _empty_plan(commit: str, *, manifest_state: str, reason: str) -> dict[str, Any]:
    return {
        "status": "blocked",
        "ready_to_apply": False,
        "requested_commit": commit,
        "manifest": {
            "state": manifest_state,
            "source": "packaged_release_manifest",
            "declarations_are_live_verified_facts": False,
            "signature_verification": "not_implemented",
        },
        "declared": None,
        "verified": {
            "ci": "not_performed",
            "artifact": "not_performed",
            "live_database": "not_observed",
            "backup_presence": "not_observed",
        },
        "pending": ["release_manifest_and_candidate_attestations"],
        "unknown": [
            "artifact_id",
            "artifact_sha256",
            "exact_ci_result",
            "live_schema_compatibility",
            "backup_presence",
        ],
        "apply": {"implemented": False, "automatic": False},
        "reasons": [reason],
        "runbook": "docs/UPDATE-PREPARE.md",
    }


def _prepare_from_manifest(commit: str, manifest_state: str, raw: bytes | None) -> dict[str, Any]:
    if manifest_state != "present" or raw is None:
        reason = {
            "missing": "release_manifest_missing",
            "invalid": "release_manifest_invalid_or_oversized",
            "unavailable": "release_manifest_unavailable",
        }.get(manifest_state, "release_manifest_unavailable")
        return _empty_plan(commit, manifest_state=manifest_state, reason=reason)

    manifest = _parse_manifest(raw)
    if manifest is None:
        return _empty_plan(commit, manifest_state="invalid", reason="release_manifest_invalid")
    candidate = next((entry for entry in manifest["candidates"] if entry["commit"] == commit), None)
    if candidate is None:
        return {
            "status": "rejected",
            "requested_commit": commit,
            "manifest": {"state": "present", "source": "packaged_release_manifest"},
            "reasons": ["commit_not_listed_in_pinned_release_manifest"],
            "apply": {"implemented": False, "automatic": False},
        }

    declared = {
        "repository": manifest["repository"],
        "commit": candidate["commit"],
        "artifact_id": candidate["artifact_id"],
        "artifact_sha256": candidate["artifact_sha256"],
        "attestations": candidate["attestations"],
    }
    att = candidate["attestations"]
    pending = ["independently_verify_manifest_declarations", "verify_target_database_and_backup"]
    if not candidate["artifact_id"] or not candidate["artifact_sha256"]:
        pending.append("build_and_attest_release_artifact")
    if att["artifact_attestation"] != "declared":
        pending.append("artifact_attestation_missing")
    if att["ci_run_id"] is None or att["ci_conclusion"] is None:
        pending.append("ci_attestation_missing")
    if att["fixture_result"] != "passed" or att["schema_from"] is None or att["schema_to"] is None:
        pending.append("schema_migration_attestation_missing")
    if att["backup_rollback_plan"] != "documented":
        pending.append("backup_rollback_plan_missing")
    return {
        "status": "blocked",
        "ready_to_apply": False,
        "requested_commit": commit,
        "manifest": {
            "state": "present_validated",
            "source": "packaged_release_manifest",
            "signature_verification": "not_implemented",
            "declarations_are_live_verified_facts": False,
        },
        "declared": declared,
        "verified": {
            "manifest_schema": "valid",
            "manifest_sha256": hashlib.sha256(raw).hexdigest(),
            "ci": "not_independently_verified",
            "artifact_integrity": "not_independently_verified",
            "live_database": "not_observed",
            "backup_presence": "not_observed",
        },
        "pending": sorted(set(pending)),
        "unknown": ["live_schema_compatibility", "target_backup_presence", "post_cutover_write_state"],
        "database": {
            "declared_schema_migration": {"from": att["schema_from"], "to": att["schema_to"]},
            "backup_presence": "unknown",
            "rollback_after_new_writes": "blocked; preserve live data and recover forward",
        },
        "apply": {"implemented": False, "automatic": False},
        "reasons": ["manifest_declarations_require_independent_verification", "apply_is_not_implemented"],
        "runbook": "docs/UPDATE-PREPARE.md",
    }


def prepare_update(commit: str) -> dict[str, Any]:
    """Prepare a plan only for a full SHA in the packaged developer manifest."""

    if not isinstance(commit, str) or not _FULL_SHA.fullmatch(commit):
        return {"status": "rejected", "reasons": ["commit_must_be_full_40_character_lowercase_sha"]}
    state, raw = _read_manifest()
    return _prepare_from_manifest(commit, state, raw)
