from __future__ import annotations

import hashlib
import io
import json
import os
import runpy
import stat
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from jarvis_core.release_inbox import (
    INBOX_REPOSITORY,
    INBOX_WORKFLOW,
    MAX_WHEEL_BYTES,
    ReleaseInbox,
    ReleaseInboxError,
    _read_zip_member,
)

NOW = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
COMMIT = "a" * 40
ARTIFACT_ID = 915005
RUN_ID = 60201
RUN_ATTEMPT = 2
ARTIFACT_NAME = f"jarvis-core-candidate-{COMMIT}"
WHEEL_NAME = "jarvis_core-0.3.0-py3-none-any.whl"


def canonical(value: dict) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")


def make_fixture(tmp_path: Path, *, entries: dict[str, bytes] | None = None, manifest_commit: str = COMMIT):
    private_key = Ed25519PrivateKey.generate()
    public_key = private_key.public_key()
    wheel = b"fixture wheel bytes; never executed"
    manifest = canonical(
        {
            "schema_version": 1,
            "repository": INBOX_REPOSITORY,
            "commit": manifest_commit,
            "artifact": {"id": WHEEL_NAME, "sha256": hashlib.sha256(wheel).hexdigest()},
            "attestations": {
                "ci": {"run_id": RUN_ID, "conclusion": "unknown"},
                "schema_migration": {"from": 4, "to": 5, "fixture_result": "passed"},
                "backup_rollback_plan": "documented",
            },
        }
    )
    archive_output = io.BytesIO()
    with zipfile.ZipFile(archive_output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in (entries or {WHEEL_NAME: wheel, "release-manifest.json": manifest}).items():
            archive.writestr(name, data)
    archive_bytes = archive_output.getvalue()
    ticket = canonical(
        {
            "schema_version": 1,
            "approval_id": "approved-915",
            "repository": INBOX_REPOSITORY,
            "workflow": INBOX_WORKFLOW,
            "run_id": RUN_ID,
            "run_attempt": RUN_ATTEMPT,
            "artifact_id": ARTIFACT_ID,
            "artifact_name": ARTIFACT_NAME,
            "commit": COMMIT,
            "archive_sha256": hashlib.sha256(archive_bytes).hexdigest(),
            "manifest_sha256": hashlib.sha256(manifest).hexdigest(),
            "wheel_sha256": hashlib.sha256(wheel).hexdigest(),
            "issued_at": "2026-12-04T11:00:00Z",
            "expires_at": "2026-12-04T13:00:00Z",
        }
    )
    source = FakeActionsSource(archive_bytes)
    stage_root = tmp_path / "staging"
    stage_root.mkdir(mode=0o700)
    stage_root.chmod(0o700)
    inbox = ReleaseInbox(
        source,
        public_key,
        staging_root=stage_root,
        expected_owner_uid=os.geteuid(),
        clock=lambda: NOW,
    )
    return private_key, public_key, source, inbox, ticket, private_key.sign(manifest), stage_root, wheel


class FakeActionsSource:
    def __init__(self, archive: bytes):
        self.archive = archive
        self.calls: list[tuple] = []
        self.run = {
            "id": RUN_ID,
            "repository": {"full_name": INBOX_REPOSITORY},
            "name": INBOX_WORKFLOW,
            "run_attempt": RUN_ATTEMPT,
            "head_sha": COMMIT,
            "status": "completed",
            "conclusion": "success",
            "run_started_at": "2026-12-04T11:00:00Z",
            "updated_at": "2026-12-04T11:45:00Z",
        }
        self.jobs = [
            {"name": name, "status": "completed", "conclusion": "success"}
            for name in ("test (3.10)", "test (3.12)", "package-candidate")
        ]
        self.metadata = {
            "id": ARTIFACT_ID,
            "name": ARTIFACT_NAME,
            "expired": False,
            "digest": "sha256:" + hashlib.sha256(archive).hexdigest(),
            "size_in_bytes": len(archive),
            "expires_at": "2026-12-18T00:00:00Z",
            "created_at": "2026-12-04T11:40:00Z",
            "workflow_run": {"id": RUN_ID, "head_sha": COMMIT},
        }

    def get_workflow_run(self, run_id: int):
        self.calls.append(("run", run_id))
        return self.run

    def get_jobs(self, run_id: int, run_attempt: int):
        self.calls.append(("jobs", run_id, run_attempt))
        return self.jobs

    def get_artifact(self, run_id: int, artifact_id: int):
        self.calls.append(("artifact", run_id, artifact_id))
        return self.metadata

    def download_artifact(self, artifact_id: int):
        self.calls.append(("download", artifact_id))
        return self.archive


def test_stages_only_exact_approved_actions_artifact_atomically(tmp_path):
    private_key, _, source, inbox, ticket, manifest_sig, root, wheel = make_fixture(tmp_path)
    destination = inbox.stage_approved(ticket, private_key.sign(ticket), manifest_sig)

    assert destination == root / "inbox-approved-915"
    assert source.calls == [
        ("run", RUN_ID),
        ("jobs", RUN_ID, RUN_ATTEMPT),
        ("artifact", RUN_ID, ARTIFACT_ID),
        ("download", ARTIFACT_ID),
    ]
    assert {path.name for path in destination.iterdir()} == {
        WHEEL_NAME,
        "release-manifest.json",
        "release-manifest.sig",
        "inbox-approval.json",
        "inbox-approval.sig",
    }
    assert (destination / WHEEL_NAME).read_bytes() == wheel
    assert stat.S_IMODE(destination.stat().st_mode) == 0o500
    assert all(stat.S_IMODE(path.stat().st_mode) == 0o400 for path in destination.iterdir())
    with pytest.raises(ReleaseInboxError, match="already been staged"):
        inbox.stage_approved(ticket, private_key.sign(ticket), manifest_sig)


def test_untrusted_ticket_stops_before_any_transport_call(tmp_path):
    private_key, _, source, inbox, ticket, manifest_sig, _, _ = make_fixture(tmp_path)
    bad_signature = private_key.sign(ticket + b"tamper")
    with pytest.raises(ReleaseInboxError, match="signature"):
        inbox.stage_approved(ticket, bad_signature, manifest_sig)
    assert source.calls == []


def test_wrong_attempt_or_artifact_metadata_stops_before_download(tmp_path):
    private_key, _, source, inbox, ticket, manifest_sig, _, _ = make_fixture(tmp_path)
    source.run["run_attempt"] = RUN_ATTEMPT - 1
    with pytest.raises(ReleaseInboxError, match="exact workflow run"):
        inbox.stage_approved(ticket, private_key.sign(ticket), manifest_sig)
    assert not any(call[0] == "download" for call in source.calls)

    source.calls.clear()
    source.run["run_attempt"] = RUN_ATTEMPT
    source.metadata["digest"] = "sha256:" + "0" * 64
    with pytest.raises(ReleaseInboxError, match="metadata"):
        inbox.stage_approved(ticket, private_key.sign(ticket), manifest_sig)
    assert not any(call[0] == "download" for call in source.calls)

    source.metadata["digest"] = "sha256:" + json.loads(ticket)["archive_sha256"]
    source.metadata["expires_at"] = "2026-12-04T11:59:00Z"
    with pytest.raises(ReleaseInboxError, match="expired"):
        inbox.stage_approved(ticket, private_key.sign(ticket), manifest_sig)
    assert not any(call[0] == "download" for call in source.calls)


def test_required_package_job_and_manifest_signature_are_hard_gates(tmp_path):
    private_key, _, source, inbox, ticket, manifest_sig, root, _ = make_fixture(tmp_path)
    source.jobs = source.jobs[:-1]
    with pytest.raises(ReleaseInboxError, match="missing required jobs"):
        inbox.stage_approved(ticket, private_key.sign(ticket), manifest_sig)
    assert not any(call[0] == "download" for call in source.calls)

    source.calls.clear()
    source.jobs.append({"name": "package-candidate", "status": "completed", "conclusion": "success"})
    with pytest.raises(ReleaseInboxError, match="manifest signature"):
        inbox.stage_approved(ticket, private_key.sign(ticket), b"x" * 64)
    assert not (root / "inbox-approved-915").exists()


def test_unrelated_jobs_do_not_hide_a_missing_package_job(tmp_path):
    private_key, _, source, inbox, ticket, manifest_sig, root, _ = make_fixture(tmp_path)
    source.jobs = [job for job in source.jobs if job["name"] != "package-candidate"]
    source.jobs.append({"name": "unrelated-docs", "status": "completed", "conclusion": "success"})
    with pytest.raises(ReleaseInboxError, match="missing required jobs"):
        inbox.stage_approved(ticket, private_key.sign(ticket), manifest_sig)
    assert not any(call[0] == "download" for call in source.calls)
    assert not (root / "inbox-approved-915").exists()


def test_owner_finalized_artifact_stages_and_passes_strict_verifier_dry_run(tmp_path):
    private_key, public_key, source, inbox, candidate_ticket, candidate_sig, root, wheel = make_fixture(tmp_path)
    candidate_manifest = zipfile.ZipFile(io.BytesIO(source.archive)).read("release-manifest.json")
    candidate_sig = private_key.sign(candidate_manifest)
    candidate_stage = inbox.stage_approved(candidate_ticket, private_key.sign(candidate_ticket), candidate_sig)

    artifact_hash = hashlib.sha256(wheel).hexdigest()
    manifest = canonical(
        {
            "schema_version": 1,
            "repository": INBOX_REPOSITORY,
            "commit": COMMIT,
            "artifact": {"id": WHEEL_NAME, "sha256": artifact_hash},
            "attestations": {
                "ci": {"run_id": RUN_ID, "conclusion": "success"},
                "schema_migration": {"from": "4", "to": "5", "fixture_result": "passed"},
                "backup_rollback_plan": "Restore sealed fixture backup before writes are opened.",
            },
        }
    )
    now = NOW
    final_approval = canonical(
        {
            "schema_version": 1,
            "approval_id": "release-ticket-001",
            "repository": INBOX_REPOSITORY,
            "commit": COMMIT,
            "artifact_sha256": artifact_hash,
            "manifest_sha256": hashlib.sha256(manifest).hexdigest(),
            "issued_at": "2026-12-04T11:00:00Z",
            "expires_at": "2026-12-04T13:00:00Z",
        }
    )
    candidate = json.loads(candidate_ticket)
    binding = canonical(
        {
            "schema_version": 1,
            "repository": INBOX_REPOSITORY,
            "commit": COMMIT,
            "run_id": RUN_ID,
            "run_attempt": RUN_ATTEMPT,
            "artifact_id": ARTIFACT_ID,
            "archive_sha256": candidate["archive_sha256"],
            "candidate_manifest_sha256": candidate["manifest_sha256"],
            "candidate_approval_id": candidate["approval_id"],
            "manifest_sha256": hashlib.sha256(manifest).hexdigest(),
            "release_approval_id": "release-ticket-001",
        }
    )
    destination = inbox.publish_owner_finalization(
        candidate_stage,
        manifest_bytes=manifest,
        manifest_signature=private_key.sign(manifest),
        approval_bytes=final_approval,
        approval_signature=private_key.sign(final_approval),
        binding_bytes=binding,
        binding_signature=private_key.sign(binding),
    )
    assert destination.name == "release-release-ticket-001"
    assert (candidate_stage / "release-manifest.json").read_bytes() != manifest
    assert (destination / "approval-ticket.json").read_bytes() == final_approval

    updater_dir = Path(__file__).resolve().parents[1] / "deploy/updater"
    sys.path.insert(0, str(updater_dir))
    runner = runpy.run_path(str(updater_dir / "update_runner.py"))
    key_dir, state, outbox = (tmp_path / name for name in ("key", "state", "outbox"))
    for path in (key_dir, state, outbox):
        path.mkdir(mode=0o700)
    public_pem = public_key.public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    pinned = key_dir / "owner.pub"
    pinned.write_bytes(public_pem)
    pinned.chmod(0o400)
    run = runner["CIRun"](
        RUN_ID,
        INBOX_REPOSITORY,
        INBOX_WORKFLOW,
        COMMIT,
        "completed",
        "success",
        RUN_ATTEMPT,
        tuple(
            runner["CIJob"](job["name"], "completed", "success")
            for job in source.jobs
            if job["name"] in {"test (3.10)", "test (3.12)", "package-candidate"}
        ),
    )

    class CI:
        def get_run(self, run_id):
            assert run_id == RUN_ID
            return run

    paths = runner["RunnerPaths"](root, pinned, os.geteuid(), os.geteuid(), state, outbox, tmp_path / "unused-token")
    verifier = runner["ReleaseVerifier"](paths, clock=lambda: now, ci_client=CI())
    verified = verifier.verify(destination.name)
    assert verified.commit == COMMIT
    assert verified.approval_id == "release-ticket-001"
    assert verified.ci_run.attempt == RUN_ATTEMPT
    assert verified.artifact_path.read_bytes() == wheel


def test_archive_path_traversal_and_wrong_commit_fail_without_publication(tmp_path):
    private_key, _, source, inbox, ticket, manifest_sig, root, _ = make_fixture(
        tmp_path,
        entries={"../outside.whl": b"wheel", "release-manifest.json": b"{}"},
    )
    with pytest.raises(ReleaseInboxError, match="one wheel and one manifest"):
        inbox.stage_approved(ticket, private_key.sign(ticket), manifest_sig)
    assert not (root / "inbox-approved-915").exists()
    assert not (tmp_path / "outside.whl").exists()
    assert source.calls[-1] == ("download", ARTIFACT_ID)


def test_signed_manifest_for_a_different_commit_is_rejected(tmp_path):
    private_key, _, source, inbox, ticket, manifest_sig, root, _ = make_fixture(tmp_path, manifest_commit="b" * 40)
    with pytest.raises(ReleaseInboxError, match="release manifest does not match"):
        inbox.stage_approved(ticket, private_key.sign(ticket), manifest_sig)
    assert source.calls[-1] == ("download", ARTIFACT_ID)
    assert not (root / "inbox-approved-915").exists()


def test_zip_symlink_entry_is_rejected():
    content = io.BytesIO()
    with zipfile.ZipFile(content, "w") as archive:
        link = zipfile.ZipInfo(WHEEL_NAME)
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        archive.writestr(link, "../../outside")
    with (
        zipfile.ZipFile(io.BytesIO(content.getvalue())) as archive,
        pytest.raises(ReleaseInboxError, match="link or non-regular"),
    ):
        _read_zip_member(archive, archive.infolist()[0], MAX_WHEEL_BYTES)


def test_archive_entry_count_is_bounded_before_member_materialization(tmp_path):
    private_key, _, source, inbox, ticket, manifest_sig, root, _ = make_fixture(
        tmp_path,
        entries={
            WHEEL_NAME: b"wheel",
            "release-manifest.json": b"manifest",
            "unexpected.txt": b"third member",
        },
    )
    with pytest.raises(ReleaseInboxError, match="bounded single-disk"):
        inbox.stage_approved(ticket, private_key.sign(ticket), manifest_sig)
    assert source.calls[-1] == ("download", ARTIFACT_ID)
    assert not (root / "inbox-approved-915").exists()


def test_expired_ticket_and_failed_ci_never_download(tmp_path):
    private_key, _, source, inbox, ticket, manifest_sig, _, _ = make_fixture(tmp_path)
    expired = json.loads(ticket)
    expired["expires_at"] = "2026-12-04T11:59:00Z"
    expired_bytes = canonical(expired)
    with pytest.raises(ReleaseInboxError, match="expired"):
        inbox.stage_approved(expired_bytes, private_key.sign(expired_bytes), manifest_sig)
    assert source.calls == []

    source.run["conclusion"] = "failure"
    with pytest.raises(ReleaseInboxError, match="exact workflow run"):
        inbox.stage_approved(ticket, private_key.sign(ticket), manifest_sig)
    assert not any(call[0] == "download" for call in source.calls)
