"""Read-only preparation for source-pinned update candidates.

The only input data is a bounded manifest installed beside the wheel under the
fixed interpreter prefix. The manifest is external to and not hashed into the
wheel. No caller-supplied path, network, subprocess, or host state is used.
Manifest fields are developer declarations, not independently verified
attestations.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from .installed_identity import installed_prefix

PINNED_REPOSITORY = "Beykus-Y/Jarvis-Core"
MAX_MANIFEST_BYTES = 16 * 1024
_FULL_SHA = re.compile(r"^[0-9a-f]{40}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_SAFE_ID = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


def _read_manifest() -> tuple[str, bytes | None]:
    """Read only the manifest at the fixed interpreter prefix, with a size bound."""

    resource = installed_prefix() / "share" / "jarvis-core" / "release-manifest.json"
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
        canonical = json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        if canonical != raw:
            return None
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if (
        not isinstance(document, dict)
        or set(document) != {"schema_version", "repository", "commit", "artifact", "attestations"}
        or document.get("schema_version") != 1
    ):
        return None
    if document.get("repository") != PINNED_REPOSITORY:
        return None
    commit = document.get("commit")
    if not isinstance(commit, str) or not _FULL_SHA.fullmatch(commit):
        return None
    artifact = document.get("artifact")
    if not isinstance(artifact, dict) or set(artifact) != {"id", "sha256"}:
        return None
    artifact_id, artifact_sha256 = artifact["id"], artifact["sha256"]
    if not isinstance(artifact_id, str) or not _SAFE_ID.fullmatch(artifact_id):
        return None
    if not isinstance(artifact_sha256, str) or not _SHA256.fullmatch(artifact_sha256):
        return None
    attestations = document.get("attestations")
    if not isinstance(attestations, dict) or set(attestations) != {"ci", "schema_migration", "backup_rollback_plan"}:
        return None
    ci, migration = attestations["ci"], attestations["schema_migration"]
    if not isinstance(ci, dict) or set(ci) != {"run_id", "conclusion"}:
        return None
    run_id, conclusion = ci["run_id"], ci["conclusion"]
    if isinstance(run_id, bool) or not isinstance(run_id, int) or run_id <= 0:
        return None
    if not isinstance(conclusion, str) or conclusion not in {"success", "failure", "cancelled", "unknown"}:
        return None
    if not isinstance(migration, dict) or set(migration) != {"from", "to", "fixture_result"}:
        return None
    migration_from, migration_to = migration["from"], migration["to"]
    if any(isinstance(v, bool) or not isinstance(v, int) or v < 0 for v in (migration_from, migration_to)):
        return None
    fixture_result = migration["fixture_result"]
    backup_plan = attestations["backup_rollback_plan"]
    if not isinstance(fixture_result, str) or fixture_result not in {"passed", "failed", "unknown"}:
        return None
    if not isinstance(backup_plan, str) or backup_plan not in {"documented", "missing"}:
        return None
    return {
        "repository": PINNED_REPOSITORY,
        "commit": commit,
        "artifact_id": artifact_id,
        "artifact_sha256": artifact_sha256,
        "attestations": {
            "ci_run_id": run_id,
            "ci_conclusion": conclusion,
            "schema_from": migration_from,
            "schema_to": migration_to,
            "fixture_result": fixture_result,
            "backup_rollback_plan": backup_plan,
        },
    }


def _empty_plan(commit: str, *, manifest_state: str, reason: str) -> dict[str, Any]:
    return {
        "status": "blocked",
        "ready_to_apply": False,
        "requested_commit": commit,
        "manifest": {
            "state": manifest_state,
            "source": "prefix_release_manifest",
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
    if manifest["commit"] != commit:
        return {
            "status": "rejected",
            "requested_commit": commit,
            "manifest": {"state": "present", "source": "prefix_release_manifest"},
            "reasons": ["commit_not_listed_in_pinned_release_manifest"],
            "apply": {"implemented": False, "automatic": False},
        }

    declared = {
        "repository": manifest["repository"],
        "commit": manifest["commit"],
        "artifact_id": manifest["artifact_id"],
        "artifact_sha256": manifest["artifact_sha256"],
        "attestations": manifest["attestations"],
    }
    att = manifest["attestations"]
    pending = ["independently_verify_manifest_declarations", "verify_target_database_and_backup"]
    if att["ci_conclusion"] != "success":
        pending.append("ci_attestation_missing")
    if att["fixture_result"] != "passed":
        pending.append("schema_migration_attestation_missing")
    if att["backup_rollback_plan"] != "documented":
        pending.append("backup_rollback_plan_missing")
    return {
        "status": "blocked",
        "ready_to_apply": False,
        "requested_commit": commit,
        "manifest": {
            "state": "present_validated",
            "source": "prefix_release_manifest",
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
    """Prepare a plan only for a full SHA in the external developer manifest."""

    if not isinstance(commit, str) or not _FULL_SHA.fullmatch(commit):
        return {"status": "rejected", "reasons": ["commit_must_be_full_40_character_lowercase_sha"]}
    state, raw = _read_manifest()
    return _prepare_from_manifest(commit, state, raw)
