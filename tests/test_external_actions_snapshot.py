from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from acceptance_support import (
    RECORDED_ATTEMPT,
    RECORDED_RUN_ID,
    RECORDED_SHA,
    SNAPSHOT_PATH,
    ConnectorSnapshotClient,
)
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from deploy.updater.update_runner import (
    APPROVAL_NAME,
    APPROVAL_SIGNATURE_NAME,
    MANIFEST_NAME,
    MANIFEST_SIGNATURE_NAME,
    ReleaseVerifier,
    RunnerPaths,
)


def _canonical(value: dict) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def _signed_stage(root: Path, ci: ConnectorSnapshotClient) -> tuple[ReleaseVerifier, str]:
    stage_root = root / "staged"
    release = stage_root / "owner_test_0001"
    trust_root = root / "trusted"
    ledger_root = root / "ledger"
    outbox_root = root / "outbox"
    for path in (stage_root, release, trust_root, ledger_root, outbox_root):
        path.mkdir(parents=True, mode=0o700)
    key = Ed25519PrivateKey.generate()
    public = key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    pinned_key = trust_root / "owner-ed25519.pub"
    pinned_key.write_bytes(public)
    pinned_key.chmod(0o400)
    artifact = b"disposable verifier-only artifact; not an installable release\n"
    artifact_hash = hashlib.sha256(artifact).hexdigest()
    manifest = {
        "schema_version": 1,
        "repository": "Beykus-Y/Jarvis-Core",
        "commit": RECORDED_SHA,
        "artifact": {"id": "fixture-candidate.whl", "sha256": artifact_hash},
        "attestations": {
            "ci": {"run_id": RECORDED_RUN_ID, "conclusion": "success"},
            "schema_migration": {"from": "4", "to": "5", "fixture_result": "passed"},
            "backup_rollback_plan": "Verifier-only temp fixture; no install or database mutation.",
        },
    }
    manifest_bytes = _canonical(manifest)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    approval = {
        "schema_version": 1,
        "approval_id": "external_snapshot_test_0001",
        "repository": "Beykus-Y/Jarvis-Core",
        "commit": RECORDED_SHA,
        "artifact_sha256": artifact_hash,
        "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
        "issued_at": now.isoformat().replace("+00:00", "Z"),
        "expires_at": (now + timedelta(minutes=10)).isoformat().replace("+00:00", "Z"),
        "run_attempt": RECORDED_ATTEMPT,
    }
    approval_bytes = _canonical(approval)
    files = {
        MANIFEST_NAME: manifest_bytes,
        MANIFEST_SIGNATURE_NAME: key.sign(manifest_bytes),
        APPROVAL_NAME: approval_bytes,
        APPROVAL_SIGNATURE_NAME: key.sign(approval_bytes),
        "fixture-candidate.whl": artifact,
    }
    for name, data in files.items():
        path = release / name
        path.write_bytes(data)
        path.chmod(0o400)
    release.chmod(0o500)
    paths = RunnerPaths(
        stage_root,
        pinned_key,
        os.getuid(),
        os.getuid(),
        ledger_root,
        outbox_root,
        root / "unused-github-token",
    )
    return ReleaseVerifier(paths, ci_client=ci), "owner_test_0001"


def test_release_verifier_uses_only_recorded_exact_external_run_jobs(tmp_path: Path):
    ci = ConnectorSnapshotClient()
    verifier, stage_id = _signed_stage(tmp_path, ci)

    result = verifier.verify(stage_id)

    assert result.commit == RECORDED_SHA
    assert result.ci_run.run_id == RECORDED_RUN_ID
    assert result.ci_run.attempt == RECORDED_ATTEMPT
    assert result.ci_run.status == "completed"
    assert result.ci_run.conclusion == "success"
    assert result.approval_id == "external_snapshot_test_0001"
    assert {job.name for job in result.ci_run.jobs} == {
        "test (3.10)",
        "test (3.12)",
        "package-candidate",
        "bundle-install-acceptance",
        "installed-runtime-systemd-acceptance",
    }


def test_external_snapshot_refuses_a_different_approved_sha():
    with pytest.raises(ValueError, match="exact approved candidate"):
        ConnectorSnapshotClient(expected_sha="f" * 40)


def test_external_snapshot_refuses_wrong_run_and_incomplete_jobs(tmp_path: Path):
    snapshot = json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))
    altered = tmp_path / "snapshot.json"
    snapshot["jobs"][0]["run_id"] += 1
    altered.write_text(json.dumps(snapshot), encoding="utf-8")
    with pytest.raises(ValueError, match="job evidence"):
        ConnectorSnapshotClient(altered)
