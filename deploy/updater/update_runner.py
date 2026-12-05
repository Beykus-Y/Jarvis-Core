#!/usr/bin/env python3
"""Offline verification and owner-invoked fixed-target update entry point.

The normal invocation only verifies a local stage. ``--apply`` is a separate,
root-only manual operation gated by a root-owned fixed-layout owner config,
one-time signed approval, live Actions verification, and a confirmed maintenance
fence. No MCP tool or arbitrary command/service/path is exposed.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import http.client
import json
import os
import re
import stat
import sys
import tempfile
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

REPOSITORY = "Beykus-Y/Jarvis-Core"
GITHUB_API_HOST = "api.github.com"
CI_WORKFLOW_NAME = "CI"
REQUIRED_CI_JOBS = frozenset({"test (3.10)", "test (3.12)", "package-candidate"})
REQUIRED_BUNDLE_CI_JOB = "bundle-install-acceptance"
MAX_GITHUB_RESPONSE_BYTES = 1024 * 1024
MANIFEST_NAME = "release-manifest.json"
MANIFEST_SIGNATURE_NAME = "release-manifest.sig"
APPROVAL_NAME = "approval-ticket.json"
APPROVAL_SIGNATURE_NAME = "approval-ticket.sig"
MAX_MANIFEST_BYTES = 64 * 1024
MAX_TICKET_BYTES = 16 * 1024
MAX_ARTIFACT_BYTES = 2 * 1024**3
MAX_APPROVAL_TTL = timedelta(hours=24)
STAGE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
SHA256_RE = re.compile(r"^[a-f0-9]{64}$")
COMMIT_RE = re.compile(r"^[a-f0-9]{40}$")
ARTIFACT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,159}$")
APPROVAL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{7,95}$")
GITHUB_TOKEN_RE = re.compile(r"^[A-Za-z0-9_]{1,512}$")


class UpdateVerificationError(ValueError):
    """A fail-closed release or filesystem validation error."""


class UpdateApplyDisabled(RuntimeError):
    """Raised when the fixed owner gates or observed maintenance fence fail."""


@dataclass(frozen=True)
class RunnerPaths:
    stage_root: Path
    pinned_public_key: Path
    expected_root_uid: int
    expected_stage_uid: int
    approval_state_root: Path
    update_outbox_root: Path
    github_actions_token: Path


@dataclass(frozen=True)
class CIJob:
    name: str
    status: str
    conclusion: str | None


@dataclass(frozen=True)
class CIRun:
    run_id: int
    repository: str
    workflow_name: str
    head_sha: str
    status: str
    conclusion: str | None
    attempt: int
    jobs: tuple[CIJob, ...]


class CIClient(Protocol):
    def get_run(self, run_id: int) -> CIRun: ...


class GitHubActionsClient:
    """Read one fixed-repository Actions run over HTTPS; never follows redirects."""

    def __init__(self, token: str, *, timeout_seconds: float = 10) -> None:
        if not isinstance(token, str) or not GITHUB_TOKEN_RE.fullmatch(token):
            raise UpdateVerificationError("GitHub read token is invalid")
        self.token = token
        self.timeout_seconds = timeout_seconds

    def _get_json(self, path: str) -> dict[str, Any]:
        if not path.startswith(f"/repos/{REPOSITORY}/actions/runs/") or ".." in path:
            raise UpdateVerificationError("GitHub API path is outside the fixed Actions endpoint")
        connection = http.client.HTTPSConnection(GITHUB_API_HOST, timeout=self.timeout_seconds)
        try:
            connection.request(
                "GET",
                path,
                headers={
                    "Accept": "application/vnd.github+json",
                    "Authorization": f"Bearer {self.token}",
                    "X-GitHub-Api-Version": "2022-11-28",
                    "User-Agent": "jarvis-core-local-update-verifier",
                },
            )
            response = connection.getresponse()
            if response.status != 200:
                raise UpdateVerificationError(f"GitHub Actions API returned HTTP {response.status}")
            raw = response.read(MAX_GITHUB_RESPONSE_BYTES + 1)
            if len(raw) > MAX_GITHUB_RESPONSE_BYTES:
                raise UpdateVerificationError("GitHub Actions API response exceeds its size limit")
            return _decode_object(raw, label="GitHub Actions response")
        except (OSError, http.client.HTTPException) as exc:
            raise UpdateVerificationError("GitHub Actions run could not be verified") from exc
        finally:
            connection.close()

    def get_run(self, run_id: int) -> CIRun:
        if type(run_id) is not int or run_id <= 0:
            raise UpdateVerificationError("CI run id is invalid")
        base = f"/repos/{REPOSITORY}/actions/runs/{run_id}"
        run = self._get_json(base)
        if type(run.get("id")) is not int or run["id"] != run_id:
            raise UpdateVerificationError("GitHub Actions returned a different run id")
        repo = run.get("repository")
        if not isinstance(repo, dict) or repo.get("full_name") != REPOSITORY:
            raise UpdateVerificationError("CI run repository does not match the fixed repository")
        workflow = run.get("name")
        sha = run.get("head_sha")
        status = run.get("status")
        conclusion = run.get("conclusion")
        if not all(isinstance(item, str) for item in (workflow, sha, status)):
            raise UpdateVerificationError("CI run response is incomplete")
        if conclusion is not None and not isinstance(conclusion, str):
            raise UpdateVerificationError("CI run conclusion is malformed")
        attempt = run.get("run_attempt")
        if type(attempt) is not int or attempt <= 0:
            raise UpdateVerificationError("CI run attempt is missing or invalid")
        jobs_response = self._get_json(f"{base}/jobs?filter=latest&per_page=100")
        jobs_raw = jobs_response.get("jobs")
        total_count = jobs_response.get("total_count")
        if (
            not isinstance(jobs_raw, list)
            or type(total_count) is not int
            or total_count > 100
            or total_count != len(jobs_raw)
        ):
            raise UpdateVerificationError("CI job response is incomplete or oversized")
        jobs: list[CIJob] = []
        for item in jobs_raw:
            if not isinstance(item, dict):
                raise UpdateVerificationError("CI job response contains an invalid item")
            name, job_status, job_conclusion = item.get("name"), item.get("status"), item.get("conclusion")
            if not isinstance(name, str) or not isinstance(job_status, str):
                raise UpdateVerificationError("CI job response is incomplete")
            if job_conclusion is not None and not isinstance(job_conclusion, str):
                raise UpdateVerificationError("CI job conclusion is malformed")
            jobs.append(CIJob(name, job_status, job_conclusion))
        after_jobs = self._get_json(base)
        after_repository = after_jobs.get("repository")
        if (
            type(after_jobs.get("id")) is not int
            or after_jobs["id"] != run_id
            or not isinstance(after_repository, dict)
            or after_repository.get("full_name") != REPOSITORY
            or after_jobs.get("name") != workflow
            or type(after_jobs.get("run_attempt")) is not int
            or after_jobs["run_attempt"] != attempt
            or after_jobs.get("head_sha") != sha
            or after_jobs.get("status") != status
            or after_jobs.get("conclusion") != conclusion
        ):
            raise UpdateVerificationError("CI run changed while its jobs were being verified")
        return CIRun(run_id, repo["full_name"], workflow, sha, status, conclusion, attempt, tuple(jobs))


def validate_ci_run(run: CIRun, *, expected_run_id: int, expected_sha: str) -> None:
    if run.run_id != expected_run_id:
        raise UpdateVerificationError("CI run id does not match the signed manifest")
    if run.repository != REPOSITORY or run.workflow_name != CI_WORKFLOW_NAME:
        raise UpdateVerificationError("CI run is not from the fixed repository CI workflow")
    if run.head_sha != expected_sha:
        raise UpdateVerificationError("CI run commit does not match the signed release commit")
    if type(run.attempt) is not int or run.attempt <= 0:
        raise UpdateVerificationError("CI run attempt is invalid")
    if run.status != "completed":
        raise UpdateVerificationError("CI run is pending and cannot authorize verification")
    if run.conclusion != "success":
        raise UpdateVerificationError("CI run did not succeed")
    jobs_by_name: dict[str, CIJob] = {}
    for job in run.jobs:
        if job.name in jobs_by_name:
            raise UpdateVerificationError("CI run contains duplicate job names")
        jobs_by_name[job.name] = job
    missing = REQUIRED_CI_JOBS - jobs_by_name.keys()
    if missing:
        raise UpdateVerificationError("CI run is missing a required Python test job")
    for name in REQUIRED_CI_JOBS:
        job = jobs_by_name[name]
        if job.status != "completed" or job.conclusion != "success":
            raise UpdateVerificationError("a required Python CI job is pending, failed, or skipped")


@dataclass(frozen=True)
class VerifiedRelease:
    stage_id: str
    commit: str
    artifact_id: str
    artifact_sha256: str
    manifest_sha256: str
    approval_id: str
    approval_expires_at: str
    manifest: dict[str, Any]
    approval: dict[str, Any]
    artifact_path: Path
    ci_run: CIRun


def _reject_json_constant(value: str) -> None:
    raise UpdateVerificationError(f"invalid JSON constant: {value}")


def _pairs_no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise UpdateVerificationError("duplicate JSON field")
        result[key] = value
    return result


def _decode_object(data: bytes, *, label: str) -> dict[str, Any]:
    try:
        value = json.loads(
            data.decode("utf-8"),
            object_pairs_hook=_pairs_no_duplicates,
            parse_constant=_reject_json_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise UpdateVerificationError(f"{label} is not valid UTF-8 JSON") from exc
    if not isinstance(value, dict):
        raise UpdateVerificationError(f"{label} must be a JSON object")
    return value


def _check_directory(path: Path, *, owner_uid: int, sealed: bool) -> os.stat_result:
    try:
        info = path.lstat()
    except OSError as exc:
        raise UpdateVerificationError("required directory is missing or inaccessible") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise UpdateVerificationError("directory boundary contains a symlink or non-directory")
    if info.st_uid != owner_uid:
        raise UpdateVerificationError("directory has an unexpected owner")
    if info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise UpdateVerificationError("directory is writable by group or others")
    if sealed and info.st_mode & stat.S_IWUSR:
        raise UpdateVerificationError("staged release directory is not sealed read-only")
    return info


def _check_directory_chain(path: Path, *, owner_uid: int) -> None:
    """Reject symlinked/unowned directory components leading to a trust root."""
    if not path.is_absolute() or ".." in path.parts:
        raise UpdateVerificationError("trust directory path is not canonical")
    current = Path("/")
    for component in path.parts:
        current = Path("/") if component == "/" else current / component
        try:
            info = current.lstat()
        except OSError as exc:
            raise UpdateVerificationError("trust directory path is missing or inaccessible") from exc
        trusted_owners = {0, 65534, owner_uid} if current in {Path("/"), Path("/tmp")} else {0, owner_uid}
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode) or info.st_uid not in trusted_owners:
            raise UpdateVerificationError("trust directory path has an unexpected owner or symlink")
        if info.st_mode & (stat.S_IWGRP | stat.S_IWOTH) and not (
            current == Path("/tmp") and info.st_mode & stat.S_ISVTX
        ):
            raise UpdateVerificationError("trust directory path is writable by group or others")


def _check_file(path: Path, *, owner_uid: int, max_bytes: int, immutable: bool = True) -> os.stat_result:
    try:
        info = path.lstat()
    except OSError as exc:
        raise UpdateVerificationError("required staged file is missing or inaccessible") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise UpdateVerificationError("staged file is not a regular non-symlink file")
    if info.st_uid != owner_uid or info.st_nlink != 1:
        raise UpdateVerificationError("staged file owner or link count is invalid")
    if info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise UpdateVerificationError("staged file is writable by group or others")
    if immutable and info.st_mode & stat.S_IWUSR:
        raise UpdateVerificationError("staged file is not sealed read-only")
    if info.st_size > max_bytes:
        raise UpdateVerificationError("staged file exceeds its size limit")
    return info


def _read_file(
    path: Path,
    *,
    owner_uid: int,
    max_bytes: int,
    immutable: bool = True,
    required_mode: int | None = None,
) -> bytes:
    info = _check_file(path, owner_uid=owner_uid, max_bytes=max_bytes, immutable=immutable)
    if required_mode is not None and stat.S_IMODE(info.st_mode) != required_mode:
        raise UpdateVerificationError("protected file has unexpected permissions")
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | os.O_CLOEXEC)
    except OSError as exc:
        raise UpdateVerificationError("staged file changed during verification") from exc
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != owner_uid
            or info.st_nlink != 1
            or info.st_size > max_bytes
            or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
            or (immutable and info.st_mode & stat.S_IWUSR)
            or (required_mode is not None and stat.S_IMODE(info.st_mode) != required_mode)
        ):
            raise UpdateVerificationError("opened staged file failed ownership checks")
        data = bytearray()
        while len(data) <= max_bytes:
            chunk = os.read(fd, min(1024 * 1024, max_bytes + 1 - len(data)))
            if not chunk:
                break
            data.extend(chunk)
        if len(data) > max_bytes:
            raise UpdateVerificationError("staged file exceeds its size limit")
        return bytes(data)
    finally:
        os.close(fd)


def _read_regular(path: Path, *, owner_uid: int, max_bytes: int, required_mode: int | None = None) -> bytes:
    """Read an installed trust file that may be root-owned but not writable."""

    return _read_file(path, owner_uid=owner_uid, max_bytes=max_bytes, immutable=True, required_mode=required_mode)


def _load_ed25519_key(data: bytes) -> Ed25519PublicKey:
    try:
        key = serialization.load_pem_public_key(data)
    except (ValueError, TypeError) as exc:
        raise UpdateVerificationError("pinned owner key is invalid") from exc
    if not isinstance(key, Ed25519PublicKey):
        raise UpdateVerificationError("pinned owner key must be Ed25519")
    return key


def _verify_signature(key: Ed25519PublicKey, signature: bytes, payload: bytes, label: str) -> None:
    if len(signature) != 64:
        raise UpdateVerificationError(f"{label} signature has an invalid length")
    try:
        key.verify(signature, payload)
    except InvalidSignature as exc:
        raise UpdateVerificationError(f"{label} signature is invalid") from exc


def _hash_file(path: Path, *, owner_uid: int) -> str:
    info = _check_file(path, owner_uid=owner_uid, max_bytes=MAX_ARTIFACT_BYTES)
    digest = hashlib.sha256()
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | os.O_CLOEXEC)
    except OSError as exc:
        raise UpdateVerificationError("artifact changed during verification") from exc
    try:
        opened = os.fstat(fd)
        if (
            not stat.S_ISREG(opened.st_mode)
            or opened.st_uid != owner_uid
            or opened.st_nlink != 1
            or opened.st_mode & (stat.S_IWGRP | stat.S_IWOTH | stat.S_IWUSR)
        ):
            raise UpdateVerificationError("opened artifact failed ownership checks")
        if opened.st_size != info.st_size or opened.st_size > MAX_ARTIFACT_BYTES:
            raise UpdateVerificationError("artifact changed during verification")
        while True:
            chunk = os.read(fd, 1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    finally:
        os.close(fd)
    return digest.hexdigest()


def _exact_fields(value: dict[str, Any], expected: set[str], label: str) -> None:
    if set(value) != expected:
        raise UpdateVerificationError(f"{label} has missing or unknown fields")


def _parse_utc(value: Any, label: str) -> datetime:
    if not isinstance(value, str) or not value.endswith("Z") or len(value) > 32:
        raise UpdateVerificationError(f"{label} must be a bounded UTC timestamp")
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as exc:
        raise UpdateVerificationError(f"{label} is invalid") from exc
    if parsed.tzinfo != timezone.utc:
        raise UpdateVerificationError(f"{label} must use UTC")
    return parsed


def _validate_manifest(manifest: dict[str, Any]) -> tuple[str, str, str]:
    _exact_fields(
        manifest,
        {"schema_version", "repository", "commit", "artifact", "attestations"},
        "release manifest",
    )
    if type(manifest["schema_version"]) is not int or manifest["schema_version"] != 1:
        raise UpdateVerificationError("unsupported release manifest schema")
    if manifest["repository"] != REPOSITORY:
        raise UpdateVerificationError("release manifest repository mismatch")
    commit = manifest["commit"]
    if not isinstance(commit, str) or not COMMIT_RE.fullmatch(commit):
        raise UpdateVerificationError("release commit must be an exact SHA-40")
    artifact = manifest["artifact"]
    if not isinstance(artifact, dict):
        raise UpdateVerificationError("release artifact must be an object")
    _exact_fields(artifact, {"id", "sha256"}, "artifact")
    artifact_id = artifact["id"]
    if (
        not isinstance(artifact_id, str)
        or not ARTIFACT_RE.fullmatch(artifact_id)
        or "/" in artifact_id
        or "\\" in artifact_id
        or not (artifact_id.endswith(".whl") or artifact_id.endswith(".tar.zst"))
    ):
        raise UpdateVerificationError("artifact id must be a wheel or bundle filename")
    artifact_hash = artifact["sha256"]
    if not isinstance(artifact_hash, str) or not SHA256_RE.fullmatch(artifact_hash):
        raise UpdateVerificationError("artifact sha256 is invalid")
    attestations = manifest["attestations"]
    if not isinstance(attestations, dict):
        raise UpdateVerificationError("attestations must be an object")
    _exact_fields(attestations, {"ci", "schema_migration", "backup_rollback_plan"}, "attestations")
    ci = attestations["ci"]
    if not isinstance(ci, dict):
        raise UpdateVerificationError("CI attestation must be an object")
    _exact_fields(ci, {"run_id", "conclusion"}, "CI attestation")
    if type(ci["run_id"]) is not int or ci["run_id"] <= 0 or ci["conclusion"] != "success":
        raise UpdateVerificationError("release requires a successful identified CI run")
    migration = attestations["schema_migration"]
    if not isinstance(migration, dict):
        raise UpdateVerificationError("schema migration attestation must be an object")
    _exact_fields(migration, {"from", "to", "fixture_result"}, "schema migration attestation")
    if (
        not isinstance(migration["from"], str)
        or not migration["from"]
        or not isinstance(migration["to"], str)
        or not migration["to"]
        or migration["from"] == migration["to"]
        or migration["fixture_result"] != "passed"
    ):
        raise UpdateVerificationError("release requires a passing schema migration fixture")
    rollback_plan = attestations["backup_rollback_plan"]
    if not isinstance(rollback_plan, str) or not rollback_plan.strip() or len(rollback_plan) > 4096:
        raise UpdateVerificationError("backup rollback plan must be present and bounded")
    return commit, artifact_id, artifact_hash


def _validate_approval(
    approval: dict[str, Any], *, manifest_hash: str, commit: str, artifact_hash: str, now: datetime
) -> tuple[str, str]:
    expected = {
        "schema_version",
        "approval_id",
        "repository",
        "commit",
        "artifact_sha256",
        "manifest_sha256",
        "issued_at",
        "expires_at",
    }
    fields = frozenset(approval)
    if fields not in {frozenset(expected), frozenset(expected | {"run_attempt"})}:
        raise UpdateVerificationError("approval ticket has missing or unknown fields")
    if type(approval["schema_version"]) is not int or approval["schema_version"] != 1:
        raise UpdateVerificationError("unsupported approval ticket schema")
    if "run_attempt" in approval and (type(approval["run_attempt"]) is not int or approval["run_attempt"] <= 0):
        raise UpdateVerificationError("approval ticket run attempt is invalid")
    approval_id = approval["approval_id"]
    if not isinstance(approval_id, str) or not APPROVAL_ID_RE.fullmatch(approval_id):
        raise UpdateVerificationError("approval id is invalid")
    if (
        approval["repository"] != REPOSITORY
        or approval["commit"] != commit
        or approval["artifact_sha256"] != artifact_hash
        or approval["manifest_sha256"] != manifest_hash
    ):
        raise UpdateVerificationError("approval ticket does not bind this exact release")
    issued_at = _parse_utc(approval["issued_at"], "approval issued_at")
    expires_at = _parse_utc(approval["expires_at"], "approval expires_at")
    if issued_at > now + timedelta(minutes=5) or expires_at <= now:
        raise UpdateVerificationError("approval ticket is expired or not yet valid")
    if expires_at <= issued_at or expires_at - issued_at > MAX_APPROVAL_TTL:
        raise UpdateVerificationError("approval ticket lifetime is invalid")
    return approval_id, expires_at.isoformat().replace("+00:00", "Z")


class ReleaseVerifier:
    def __init__(
        self,
        paths: RunnerPaths,
        *,
        clock: Callable[[], datetime] | None = None,
        ci_client: CIClient | None = None,
    ) -> None:
        self.paths = paths
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.ci_client = ci_client

    def _ci_client(self) -> CIClient:
        if self.ci_client is not None:
            return self.ci_client
        _check_directory_chain(self.paths.github_actions_token.parent, owner_uid=self.paths.expected_root_uid)
        token_bytes = _read_regular(
            self.paths.github_actions_token,
            owner_uid=self.paths.expected_root_uid,
            max_bytes=513,
            required_mode=0o400,
        )
        try:
            token = token_bytes.decode("ascii")
        except UnicodeDecodeError as exc:
            raise UpdateVerificationError("GitHub read token is not valid ASCII") from exc
        if token.endswith("\n"):
            token = token[:-1]
        if "\n" in token or "\r" in token:
            raise UpdateVerificationError("GitHub read token file must contain one token")
        return GitHubActionsClient(token)

    def verify(self, stage_id: str) -> VerifiedRelease:
        if not isinstance(stage_id, str) or not STAGE_ID_RE.fullmatch(stage_id):
            raise UpdateVerificationError("stage id is invalid")
        _check_directory_chain(self.paths.stage_root, owner_uid=self.paths.expected_root_uid)
        _check_directory(self.paths.stage_root, owner_uid=self.paths.expected_root_uid, sealed=False)
        release_dir = self.paths.stage_root / stage_id
        _check_directory(release_dir, owner_uid=self.paths.expected_stage_uid, sealed=True)
        _check_directory_chain(self.paths.pinned_public_key.parent, owner_uid=self.paths.expected_root_uid)
        key_data = _read_regular(
            self.paths.pinned_public_key,
            owner_uid=self.paths.expected_root_uid,
            max_bytes=4096,
        )
        key = _load_ed25519_key(key_data)
        entries = {entry.name for entry in release_dir.iterdir()}
        expected_base = {MANIFEST_NAME, MANIFEST_SIGNATURE_NAME, APPROVAL_NAME, APPROVAL_SIGNATURE_NAME}
        if not expected_base <= entries:
            raise UpdateVerificationError("staged release is incomplete")
        if len(entries) != len(expected_base) + 1:
            raise UpdateVerificationError("staged release contains unknown files")
        manifest_bytes = _read_file(
            release_dir / MANIFEST_NAME, owner_uid=self.paths.expected_stage_uid, max_bytes=MAX_MANIFEST_BYTES
        )
        manifest_sig = _read_file(
            release_dir / MANIFEST_SIGNATURE_NAME, owner_uid=self.paths.expected_stage_uid, max_bytes=64
        )
        _verify_signature(key, manifest_sig, manifest_bytes, "release manifest")
        manifest = _decode_object(manifest_bytes, label="release manifest")
        commit, artifact_id, artifact_hash = _validate_manifest(manifest)
        if artifact_id not in entries:
            raise UpdateVerificationError("manifest artifact is missing from the staged release")
        artifact_path = release_dir / artifact_id
        measured_artifact_hash = _hash_file(artifact_path, owner_uid=self.paths.expected_stage_uid)
        if measured_artifact_hash != artifact_hash:
            raise UpdateVerificationError("staged artifact digest mismatch")
        approval_bytes = _read_file(
            release_dir / APPROVAL_NAME, owner_uid=self.paths.expected_stage_uid, max_bytes=MAX_TICKET_BYTES
        )
        approval_sig = _read_file(
            release_dir / APPROVAL_SIGNATURE_NAME, owner_uid=self.paths.expected_stage_uid, max_bytes=64
        )
        _verify_signature(key, approval_sig, approval_bytes, "approval ticket")
        approval = _decode_object(approval_bytes, label="approval ticket")
        manifest_hash = hashlib.sha256(manifest_bytes).hexdigest()
        approval_id, expiry = _validate_approval(
            approval,
            manifest_hash=manifest_hash,
            commit=commit,
            artifact_hash=artifact_hash,
            now=self.clock(),
        )
        ci_run_id = manifest["attestations"]["ci"]["run_id"]
        ci_run = self._ci_client().get_run(ci_run_id)
        validate_ci_run(ci_run, expected_run_id=ci_run_id, expected_sha=commit)
        if artifact_id.endswith(".tar.zst"):
            if approval.get("run_attempt") != ci_run.attempt:
                raise UpdateVerificationError("bundle approval attempt does not match the verified CI run")
            bundle_job = [job for job in ci_run.jobs if job.name == REQUIRED_BUNDLE_CI_JOB]
            if len(bundle_job) != 1 or bundle_job[0].status != "completed" or bundle_job[0].conclusion != "success":
                raise UpdateVerificationError("bundle CI install acceptance job is pending, missing, or unsuccessful")
        return VerifiedRelease(
            stage_id,
            commit,
            artifact_id,
            artifact_hash,
            manifest_hash,
            approval_id,
            expiry,
            manifest,
            approval,
            artifact_path,
            ci_run,
        )


def _strict_state_file(path: Path, *, owner_uid: int, max_bytes: int = 1024 * 1024) -> dict[str, Any]:
    try:
        path.lstat()
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise UpdateVerificationError("updater state file is inaccessible") from exc
    data = _read_file(path, owner_uid=owner_uid, max_bytes=max_bytes, immutable=False)
    return _decode_object(data, label="updater state")


def _atomic_write(path: Path, data: bytes, *, mode: int = 0o600) -> None:
    directory = path.parent
    _check_directory(directory, owner_uid=os.getuid(), sealed=False)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=directory)
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb", closefd=True) as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        with suppress(FileNotFoundError):
            tmp_path.unlink()


class ReplayLedger:
    """Durable idempotency state outside the application database snapshot."""

    def __init__(self, state_root: Path, *, owner_uid: int) -> None:
        self.state_root = state_root
        self.owner_uid = owner_uid

    def consume(self, approval_id: str, *, consumed_at: str) -> None:
        _check_directory(self.state_root, owner_uid=self.owner_uid, sealed=False)
        lock_path = self.state_root / "update.lock"
        lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            lock_info = os.fstat(lock_fd)
            if (
                not stat.S_ISREG(lock_info.st_mode)
                or lock_info.st_uid != self.owner_uid
                or lock_info.st_nlink != 1
                or lock_info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
            ):
                raise UpdateVerificationError("updater lock file failed ownership checks")
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            ledger_path = self.state_root / "used-approvals.json"
            ledger = _strict_state_file(ledger_path, owner_uid=self.owner_uid)
            if any(not isinstance(k, str) or not APPROVAL_ID_RE.fullmatch(k) for k in ledger):
                raise UpdateVerificationError("replay ledger contains invalid ids")
            for value in ledger.values():
                _parse_utc(value, "replay timestamp")
            if approval_id in ledger:
                raise UpdateVerificationError("approval ticket has already been consumed")
            ledger[approval_id] = consumed_at
            _atomic_write(
                ledger_path,
                json.dumps(ledger, sort_keys=True, separators=(",", ":")).encode("utf-8"),
            )
        except BlockingIOError as exc:
            raise UpdateVerificationError("another update holds the local lock") from exc
        finally:
            os.close(lock_fd)


@dataclass(frozen=True)
class HealthReport:
    database: bool
    worker: bool
    supervisor: bool
    api: bool
    mcp_read: bool
    mcp_write_closed: bool
    write_fence_held: bool

    @property
    def all_passed(self) -> bool:
        return all(
            (
                self.database,
                self.worker,
                self.supervisor,
                self.api,
                self.mcp_read,
                self.mcp_write_closed,
                self.write_fence_held,
            )
        )


@dataclass(frozen=True)
class MaintenanceSnapshot:
    """Small read-only maintenance observation used by the test transaction model."""

    mode: str
    generation: int | None
    active: int | None
    active_tasks_known: bool
    accepting_work: bool | None


class FakeTarget(Protocol):
    """Test-only transaction target. No production adapter ships in this P0."""

    root: Path

    def fence_writes(self) -> bool: ...

    def wait_quiescent(self, timeout_seconds: float) -> bool: ...

    def stop_writers(self) -> bool: ...

    def backup(self) -> str: ...

    def migrate(self, release: VerifiedRelease) -> bool: ...

    def stage_release(self, release: VerifiedRelease) -> bool: ...

    def switch_atomically(self, commit: str) -> bool: ...

    def restart_under_fence(self) -> bool: ...

    def health_check_under_fence(self) -> HealthReport: ...

    def fence_state(self) -> bool | None: ...

    def maintenance_snapshot(self) -> MaintenanceSnapshot | None: ...

    def restore_backup(self, backup_id: str) -> bool: ...

    def restore_release(self, previous_commit: str | None) -> bool: ...

    def enqueue_update_event(self, release: VerifiedRelease, status: str) -> bool: ...

    def release_fence(self) -> bool: ...


@dataclass(frozen=True)
class TransactionResult:
    status: str
    commit: str
    rollback: str
    reason: str | None = None


class UpdateCoordinator:
    """Ordered fake-target transaction used by tests; production apply is absent."""

    def __init__(self, ledger: ReplayLedger, *, drain_timeout_seconds: float = 25) -> None:
        self.ledger = ledger
        self.drain_timeout_seconds = drain_timeout_seconds

    @staticmethod
    def _held_generation(snapshot: MaintenanceSnapshot | None, *, expected: int | None = None) -> int | None:
        if not isinstance(snapshot, MaintenanceSnapshot):
            return None
        if (
            snapshot.mode != "health_only"
            or type(snapshot.generation) is not int
            or snapshot.generation <= 0
            or (expected is not None and snapshot.generation != expected)
            or type(snapshot.active) is not int
            or snapshot.active != 0
            or snapshot.active_tasks_known is not True
            or snapshot.accepting_work is not False
        ):
            return None
        return snapshot.generation

    @classmethod
    def _read_held_generation(cls, target: FakeTarget, *, expected: int | None = None) -> int | None:
        try:
            snapshot = target.maintenance_snapshot()
        except Exception:
            return None
        return cls._held_generation(snapshot, expected=expected)

    @staticmethod
    def _fence_is_confirmed(target: FakeTarget) -> bool:
        try:
            return target.fence_state() is True
        except Exception:
            return False

    @staticmethod
    def _abort_before_backup(target: FakeTarget, release: VerifiedRelease, reason: str) -> TransactionResult:
        try:
            fence_state = target.fence_state()
        except Exception:
            fence_state = None
        if fence_state is False:
            return TransactionResult("aborted", release.commit, "not_needed", reason)
        if fence_state is True:
            try:
                if target.release_fence():
                    return TransactionResult("aborted", release.commit, "not_needed", reason)
            except Exception:
                pass
        return TransactionResult("manual_recovery", release.commit, "not_attempted", "could not safely release fence")

    def apply_to_fake_target(self, release: VerifiedRelease, target: FakeTarget) -> TransactionResult:
        _check_directory(target.root, owner_uid=os.getuid(), sealed=False)
        lock_path = target.root / ".jarvis-update.lock"
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            lock_info = os.fstat(fd)
            if not stat.S_ISREG(lock_info.st_mode) or lock_info.st_uid != os.getuid() or lock_info.st_nlink != 1:
                raise UpdateVerificationError("fake-target lock failed ownership checks")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise UpdateVerificationError("another local update holds the target lock") from exc
            self.ledger.consume(
                release.approval_id,
                consumed_at=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            )
            previous_commit = _fake_current_commit(target.root)
            try:
                fence_acquired = target.fence_writes()
            except Exception:
                fence_acquired = False
            if not fence_acquired:
                return self._abort_before_backup(target, release, "write fence unavailable")
            try:
                quiescent = target.wait_quiescent(self.drain_timeout_seconds)
            except Exception:
                quiescent = False
            if not quiescent:
                return self._abort_before_backup(target, release, "drain timed out")
            try:
                writers_stopped = target.stop_writers()
            except Exception:
                writers_stopped = False
            if not writers_stopped:
                return self._abort_before_backup(target, release, "writer stop failed")
            expected_generation = self._read_held_generation(target)
            if expected_generation is None:
                return TransactionResult(
                    "manual_recovery", release.commit, "not_attempted", "maintenance fence evidence unavailable"
                )
            try:
                backup_id = target.backup()
            except Exception:
                backup_id = None
            if not backup_id:
                return self._abort_before_backup(target, release, "backup failed")
            try:
                if not target.migrate(release):
                    raise RuntimeError("migration failed")
                if not target.stage_release(release):
                    raise RuntimeError("release staging failed")
                if not target.switch_atomically(release.commit):
                    raise RuntimeError("atomic release switch failed")
                if not target.restart_under_fence():
                    raise RuntimeError("restart failed")
                health = target.health_check_under_fence()
                if not health.write_fence_held:
                    return TransactionResult(
                        "manual_recovery", release.commit, "not_attempted", "health could not confirm write fence"
                    )
                if self._read_held_generation(target, expected=expected_generation) is None:
                    return TransactionResult(
                        "manual_recovery",
                        release.commit,
                        "not_attempted",
                        "maintenance generation changed after health",
                    )
                if not self._fence_is_confirmed(target):
                    return TransactionResult(
                        "manual_recovery", release.commit, "not_attempted", "write fence changed after health check"
                    )
                if not health.all_passed:
                    raise RuntimeError("fenced health checks failed")
                if not target.enqueue_update_event(release, "ready_to_unfence"):
                    raise RuntimeError("durable update status enqueue failed")
                if self._read_held_generation(target, expected=expected_generation) is None:
                    return TransactionResult(
                        "manual_recovery",
                        release.commit,
                        "not_attempted",
                        "maintenance generation changed before resume",
                    )
                if not self._fence_is_confirmed(target):
                    return TransactionResult(
                        "manual_recovery", release.commit, "not_attempted", "write fence changed before release"
                    )
                if not target.release_fence():
                    return TransactionResult(
                        "manual_recovery", release.commit, "not_attempted", "fence release unknown"
                    )
                if not target.enqueue_update_event(release, "succeeded"):
                    return TransactionResult(
                        "manual_recovery", release.commit, "not_attempted", "final status write failed after release"
                    )
                return TransactionResult("succeeded", release.commit, "not_needed")
            except Exception as exc:  # test target only; never hides an uncertain write boundary
                if self._read_held_generation(target, expected=expected_generation) is None:
                    return TransactionResult(
                        "manual_recovery",
                        release.commit,
                        "not_attempted",
                        "maintenance fence generation or active evidence is unknown",
                    )
                if not self._fence_is_confirmed(target):
                    return TransactionResult("manual_recovery", release.commit, "not_attempted", type(exc).__name__)
                try:
                    release_ok = target.restore_release(previous_commit)
                except Exception:
                    release_ok = False
                if not release_ok:
                    return TransactionResult("manual_recovery", release.commit, "failed", type(exc).__name__)
                if self._read_held_generation(target, expected=expected_generation) is None:
                    return TransactionResult(
                        "manual_recovery",
                        release.commit,
                        "not_attempted",
                        "maintenance fence changed before database rollback",
                    )
                try:
                    backup_ok = target.restore_backup(backup_id)
                except Exception:
                    backup_ok = False
                if not backup_ok:
                    return TransactionResult("manual_recovery", release.commit, "failed", type(exc).__name__)
                try:
                    event_recorded = target.enqueue_update_event(release, "rolled_back")
                except Exception:
                    event_recorded = False
                if not event_recorded:
                    return TransactionResult(
                        "manual_recovery", release.commit, "completed", "rollback event enqueue failed"
                    )
                try:
                    fence_released = target.release_fence()
                except Exception:
                    fence_released = False
                if not fence_released:
                    return TransactionResult("manual_recovery", release.commit, "completed", "fence release unknown")
                return TransactionResult("rolled_back", release.commit, "completed", type(exc).__name__)
        finally:
            os.close(fd)


def _fake_current_commit(target_root: Path) -> str | None:
    pointer = target_root / "active-release.json"
    if not pointer.exists():
        return None
    value = _decode_object(
        _read_file(pointer, owner_uid=os.getuid(), max_bytes=4096, immutable=False), label="fake target pointer"
    )
    commit = value.get("commit")
    if commit is not None and (not isinstance(commit, str) or not COMMIT_RE.fullmatch(commit)):
        raise UpdateVerificationError("fake target pointer is invalid")
    return commit


def _cli_paths() -> RunnerPaths:
    import pwd

    try:
        stage_uid = pwd.getpwnam("jarvis-core").pw_uid
    except KeyError as exc:
        raise UpdateVerificationError("jarvis-core staging account is unavailable") from exc
    return RunnerPaths(
        Path("/var/lib/jarvis-core-updater/staged"),
        Path("/etc/jarvis-core-updater/owner-ed25519.pub"),
        0,
        stage_uid,
        Path("/var/lib/jarvis-core-updater/state"),
        Path("/var/lib/jarvis-core-updater/update-outbox"),
        Path("/etc/jarvis-core-updater/github-actions-read-token"),
    )


class _PinnedReleaseVerifier:
    """Bind every verification pass to the owner's exact SHA and bundle digest."""

    def __init__(self, verifier: ReleaseVerifier, *, commit: str, artifact_sha256: str) -> None:
        self.verifier = verifier
        self.commit = commit
        self.artifact_sha256 = artifact_sha256

    def verify(self, stage_id: str) -> VerifiedRelease:
        release = self.verifier.verify(stage_id)
        if release.commit != self.commit or release.artifact_sha256 != self.artifact_sha256:
            raise UpdateVerificationError("verified stage does not match the owner-pinned candidate")
        return release


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify or owner-apply a locally staged Jarvis Core release.")
    parser.add_argument(
        "--apply",
        action="store_true",
        help="apply the one candidate pinned in the root-owned operator config (root only)",
    )
    parser.add_argument("stage_id", help="local staged release identifier")
    args = parser.parse_args(argv)
    try:
        if not args.apply:
            verified = ReleaseVerifier(_cli_paths()).verify(args.stage_id)
            print(
                json.dumps(
                    {
                        "status": "verified_dry_run",
                        "apply_enabled": False,
                        "commit": verified.commit,
                        "artifact": verified.artifact_id,
                        "artifact_sha256": verified.artifact_sha256,
                        "approval_id": verified.approval_id,
                        "approval_expires_at": verified.approval_expires_at,
                        "ci": _ci_summary(verified.ci_run),
                    },
                    sort_keys=True,
                )
            )
            return 0
        if os.geteuid() != 0:
            raise UpdateApplyDisabled("owner apply entry point requires root")

        from .apply_adapter import ApplyAdapter, FileMaintenanceTokenSource, FixedSystemApplyTarget
        from .operator_config import load_owner_apply_config

        config = load_owner_apply_config()
        paths = _cli_paths()
        verifier = _PinnedReleaseVerifier(
            ReleaseVerifier(paths),
            commit=config.commit,
            artifact_sha256=config.artifact_sha256,
        )
        target = FixedSystemApplyTarget(FileMaintenanceTokenSource(), operator_config=config)
        adapter = ApplyAdapter(
            verifier,
            ReplayLedger(paths.approval_state_root, owner_uid=0),
            target,
            enabled=config.enabled,
            operator_authorized=True,
        )
        result = adapter.apply(args.stage_id)
        print(
            json.dumps(
                {
                    "status": result.status,
                    "commit": result.commit,
                    "rollback": result.rollback,
                    "reason": result.reason,
                },
                sort_keys=True,
            )
        )
        return 0 if result.status in {"succeeded", "rolled_back"} else 3
    except (UpdateVerificationError, UpdateApplyDisabled, OSError) as exc:
        print(json.dumps({"status": "rejected", "reason": str(exc)}), file=sys.stderr)
        return 2


def _ci_summary(run: CIRun) -> dict[str, Any]:
    return {
        "repository": run.repository,
        "workflow": run.workflow_name,
        "run_id": run.run_id,
        "attempt": run.attempt,
        "head_sha": run.head_sha,
        "conclusion": run.conclusion,
        "required_jobs": [
            {
                "name": name,
                "status": next(job.status for job in run.jobs if job.name == name),
                "conclusion": next(job.conclusion for job in run.jobs if job.name == name),
            }
            for name in sorted(REQUIRED_CI_JOBS | {REQUIRED_BUNDLE_CI_JOB})
        ],
    }


if __name__ == "__main__":
    raise SystemExit(main())
