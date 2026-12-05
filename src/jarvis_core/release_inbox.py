"""Fail-closed staging for one owner-approved GitHub Actions artifact.

This module has no HTTP implementation, CLI, MCP tool, poller, or apply path.
The Actions transport is an injected interface so redirect handling can be
implemented only after a concrete blob-host contract is approved and tested.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import stat
import struct
import tempfile
import zipfile
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

INBOX_REPOSITORY = "Beykus-Y/Jarvis-Core"
INBOX_WORKFLOW = "CI"
REQUIRED_JOBS = frozenset({"test (3.10)", "test (3.12)", "package-candidate"})
INBOX_STAGING_ROOT = Path("/var/lib/jarvis-core-updater/artifact-inbox")
MAX_TICKET_BYTES = 16 * 1024
MAX_MANIFEST_BYTES = 16 * 1024
MAX_SIGNATURE_BYTES = 64
MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
MAX_WHEEL_BYTES = 96 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 2
MAX_CENTRAL_DIRECTORY_BYTES = 4096
MAX_TICKET_TTL = timedelta(hours=24)
_SHA40 = re.compile(r"^[0-9a-f]{40}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_APPROVAL_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{7,63}$")
_WHEEL = re.compile(r"^jarvis_core-[A-Za-z0-9_.+!-]{1,180}\.whl$")


class ReleaseInboxError(ValueError):
    """The approval, GitHub evidence, archive, or staging destination is invalid."""


class ActionsArtifactSource(Protocol):
    """Fixed-repository Actions API abstraction; implementations accept IDs only.

    Production HTTP remains intentionally unimplemented until the redirect
    host is reviewed. A future adapter must keep authorization on api.github.com,
    validate exactly one HTTPS redirect against a narrow host allowlist, and
    never forward the API token to the blob host. Tests use fake sources only.
    """

    def get_workflow_run(self, run_id: int) -> Mapping[str, Any]: ...

    def get_jobs(self, run_id: int, run_attempt: int) -> Sequence[Mapping[str, Any]]: ...

    def get_artifact(self, run_id: int, artifact_id: int) -> Mapping[str, Any]: ...

    def download_artifact(self, artifact_id: int) -> bytes: ...


@dataclass(frozen=True)
class ApprovedArtifact:
    approval_id: str
    repository: str
    workflow: str
    run_id: int
    run_attempt: int
    artifact_id: int
    artifact_name: str
    commit: str
    archive_sha256: str
    manifest_sha256: str
    wheel_sha256: str
    issued_at: datetime
    expires_at: datetime
    raw_ticket: bytes
    ticket_signature: bytes


def _decode_canonical_object(raw: bytes, label: str, max_bytes: int) -> dict[str, Any]:
    if not isinstance(raw, bytes) or len(raw) > max_bytes:
        raise ReleaseInboxError(f"{label} is oversized or unavailable")

    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in items:
            if key in result:
                raise ReleaseInboxError(f"{label} contains duplicate fields")
            result[key] = value
        return result

    try:
        document = json.loads(raw.decode("utf-8"), object_pairs_hook=pairs)
        canonical = json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
        raise ReleaseInboxError(f"{label} is not canonical JSON") from exc
    if not isinstance(document, dict) or canonical != raw:
        raise ReleaseInboxError(f"{label} is not a canonical object")
    return document


def _parse_utc(value: Any, label: str) -> datetime:
    if not isinstance(value, str) or not value.endswith("Z"):
        raise ReleaseInboxError(f"{label} must be a UTC timestamp")
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as exc:
        raise ReleaseInboxError(f"{label} is invalid") from exc
    return parsed.astimezone(timezone.utc)


def verify_approval_ticket(
    ticket_bytes: bytes,
    ticket_signature: bytes,
    owner_key: Ed25519PublicKey,
    *,
    now: datetime | None = None,
) -> ApprovedArtifact:
    """Verify the owner-signed, exact run/attempt/artifact authorization."""
    if not isinstance(ticket_bytes, bytes) or len(ticket_bytes) > MAX_TICKET_BYTES:
        raise ReleaseInboxError("approval ticket is oversized or unavailable")
    if not isinstance(ticket_signature, bytes) or len(ticket_signature) != MAX_SIGNATURE_BYTES:
        raise ReleaseInboxError("approval signature has an invalid size")
    try:
        owner_key.verify(ticket_signature, ticket_bytes)
    except (InvalidSignature, ValueError, TypeError) as exc:
        raise ReleaseInboxError("approval signature is invalid") from exc
    ticket = _decode_canonical_object(ticket_bytes, "approval ticket", MAX_TICKET_BYTES)
    expected = {
        "schema_version",
        "approval_id",
        "repository",
        "workflow",
        "run_id",
        "run_attempt",
        "artifact_id",
        "artifact_name",
        "commit",
        "archive_sha256",
        "manifest_sha256",
        "wheel_sha256",
        "issued_at",
        "expires_at",
    }
    if set(ticket) != expected or type(ticket["schema_version"]) is not int or ticket["schema_version"] != 1:
        raise ReleaseInboxError("approval ticket schema is invalid")
    approval_id = ticket["approval_id"]
    commit = ticket["commit"]
    if not isinstance(approval_id, str) or not _APPROVAL_ID.fullmatch(approval_id):
        raise ReleaseInboxError("approval id is invalid")
    if ticket["repository"] != INBOX_REPOSITORY or ticket["workflow"] != INBOX_WORKFLOW:
        raise ReleaseInboxError("approval ticket target is not the fixed repository workflow")
    if not isinstance(commit, str) or not _SHA40.fullmatch(commit):
        raise ReleaseInboxError("approved commit is invalid")
    for key in ("archive_sha256", "manifest_sha256", "wheel_sha256"):
        if not isinstance(ticket[key], str) or not _SHA256.fullmatch(ticket[key]):
            raise ReleaseInboxError(f"approval ticket {key} is invalid")
    for key in ("run_id", "run_attempt", "artifact_id"):
        if type(ticket[key]) is not int or ticket[key] <= 0:
            raise ReleaseInboxError(f"approval ticket {key} is invalid")
    expected_name = f"jarvis-core-candidate-{commit}"
    if ticket["artifact_name"] != expected_name:
        raise ReleaseInboxError("approval ticket artifact name does not match the commit")
    issued_at = _parse_utc(ticket["issued_at"], "approval issued_at")
    expires_at = _parse_utc(ticket["expires_at"], "approval expires_at")
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        raise ReleaseInboxError("clock must be timezone-aware")
    current = current.astimezone(timezone.utc)
    if issued_at > current + timedelta(minutes=5) or expires_at <= current:
        raise ReleaseInboxError("approval ticket is expired or not yet valid")
    if expires_at <= issued_at or expires_at - issued_at > MAX_TICKET_TTL:
        raise ReleaseInboxError("approval ticket lifetime is invalid")
    return ApprovedArtifact(
        approval_id=approval_id,
        repository=ticket["repository"],
        workflow=ticket["workflow"],
        run_id=ticket["run_id"],
        run_attempt=ticket["run_attempt"],
        artifact_id=ticket["artifact_id"],
        artifact_name=ticket["artifact_name"],
        commit=commit,
        archive_sha256=ticket["archive_sha256"],
        manifest_sha256=ticket["manifest_sha256"],
        wheel_sha256=ticket["wheel_sha256"],
        issued_at=issued_at,
        expires_at=expires_at,
        raw_ticket=ticket_bytes,
        ticket_signature=ticket_signature,
    )


def _check_run_and_jobs(approval: ApprovedArtifact, source: ActionsArtifactSource) -> Mapping[str, Any]:
    run = source.get_workflow_run(approval.run_id)
    repository = run.get("repository") if isinstance(run, Mapping) else None
    repository_name = repository.get("full_name") if isinstance(repository, Mapping) else None
    if (
        not isinstance(run, Mapping)
        or type(run.get("id")) is not int
        or run.get("id") != approval.run_id
        or repository_name != INBOX_REPOSITORY
        or run.get("name") != INBOX_WORKFLOW
        or type(run.get("run_attempt")) is not int
        or run.get("run_attempt") != approval.run_attempt
        or run.get("head_sha") != approval.commit
        or run.get("status") != "completed"
        or run.get("conclusion") != "success"
    ):
        raise ReleaseInboxError("the approved exact workflow run is not successful")
    raw_jobs = source.get_jobs(approval.run_id, approval.run_attempt)
    if not isinstance(raw_jobs, Sequence) or isinstance(raw_jobs, (str, bytes)):
        raise ReleaseInboxError("workflow job list is invalid")
    jobs: dict[str, Mapping[str, Any]] = {}
    for job in raw_jobs:
        if not isinstance(job, Mapping):
            raise ReleaseInboxError("workflow job list contains an invalid item")
        name = job.get("name")
        if not isinstance(name, str) or name in jobs:
            raise ReleaseInboxError("workflow jobs are incomplete or duplicated")
        jobs[name] = job
    if not REQUIRED_JOBS.issubset(jobs):
        raise ReleaseInboxError("workflow run is missing required jobs")
    for name in REQUIRED_JOBS:
        job = jobs[name]
        if job.get("status") != "completed" or job.get("conclusion") != "success":
            raise ReleaseInboxError("a required test or package job did not succeed")
    return run


def _validate_artifact_metadata(
    approval: ApprovedArtifact,
    metadata: Mapping[str, Any],
    run: Mapping[str, Any],
    *,
    now: datetime,
) -> None:
    if not isinstance(metadata, Mapping):
        raise ReleaseInboxError("artifact metadata is invalid")
    if (
        type(metadata.get("id")) is not int
        or metadata.get("id") != approval.artifact_id
        or metadata.get("name") != approval.artifact_name
        or metadata.get("expired") is not False
        or metadata.get("digest") != f"sha256:{approval.archive_sha256}"
    ):
        raise ReleaseInboxError("artifact metadata does not match the signed approval")
    size = metadata.get("size_in_bytes")
    if type(size) is not int or not 0 < size <= MAX_ARCHIVE_BYTES:
        raise ReleaseInboxError("artifact size is invalid or exceeds its limit")
    workflow_run = metadata.get("workflow_run")
    if (
        not isinstance(workflow_run, Mapping)
        or type(workflow_run.get("id")) is not int
        or workflow_run.get("id") != approval.run_id
        or workflow_run.get("head_sha") != approval.commit
    ):
        raise ReleaseInboxError("artifact is not attached to the approved workflow run")
    expires_at = _parse_utc(metadata.get("expires_at"), "artifact expires_at")
    if expires_at <= now:
        raise ReleaseInboxError("artifact has expired")
    run_started = _parse_utc(run.get("run_started_at"), "workflow run_started_at")
    run_updated = _parse_utc(run.get("updated_at"), "workflow updated_at")
    created_at = _parse_utc(metadata.get("created_at"), "artifact created_at")
    if created_at < run_started or created_at > run_updated:
        raise ReleaseInboxError("artifact creation time is outside the approved workflow attempt")


def _read_zip_member(archive: zipfile.ZipFile, info: zipfile.ZipInfo, limit: int) -> bytes:
    if info.file_size > limit or info.file_size < 0 or info.is_dir():
        raise ReleaseInboxError("artifact archive entry size or type is invalid")
    unix_mode = info.external_attr >> 16
    file_type = stat.S_IFMT(unix_mode)
    if file_type not in {0, stat.S_IFREG}:
        raise ReleaseInboxError("artifact archive contains a link or non-regular file")
    if "/" in info.filename or "\\" in info.filename or info.filename in {".", ".."}:
        raise ReleaseInboxError("artifact archive contains a path")
    with archive.open(info, "r") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit or len(raw) != info.file_size:
        raise ReleaseInboxError("artifact archive entry exceeds its declared bounds")
    return raw


def _preflight_zip_index(archive_bytes: bytes) -> None:
    """Bound central-directory parsing before zipfile materializes its entries."""
    search_from = max(0, len(archive_bytes) - (65_535 + 22))
    end_record = archive_bytes.rfind(b"PK\x05\x06", search_from)
    if end_record < 0 or end_record + 22 > len(archive_bytes):
        raise ReleaseInboxError("artifact ZIP end record is missing")
    _, disk, directory_disk, disk_entries, entries, directory_size, directory_offset, comment_size = struct.unpack_from(
        "<4s4H2LH", archive_bytes, end_record
    )
    if (
        disk != 0
        or directory_disk != 0
        or disk_entries != MAX_ARCHIVE_ENTRIES
        or entries != MAX_ARCHIVE_ENTRIES
        or directory_size > MAX_CENTRAL_DIRECTORY_BYTES
        or directory_offset + directory_size != end_record
        or end_record + 22 + comment_size != len(archive_bytes)
    ):
        raise ReleaseInboxError("artifact ZIP index is not a bounded single-disk archive")


def _unpack_candidate(
    archive_bytes: bytes,
    approval: ApprovedArtifact,
) -> tuple[str, bytes, bytes]:
    if not isinstance(archive_bytes, bytes) or not 0 < len(archive_bytes) <= MAX_ARCHIVE_BYTES:
        raise ReleaseInboxError("downloaded artifact archive exceeds its limit")
    if hashlib.sha256(archive_bytes).hexdigest() != approval.archive_sha256:
        raise ReleaseInboxError("downloaded artifact archive digest mismatch")
    _preflight_zip_index(archive_bytes)
    try:
        with zipfile.ZipFile(io.BytesIO(archive_bytes), "r") as archive:
            entries = archive.infolist()
            if len(entries) != MAX_ARCHIVE_ENTRIES or len({entry.filename for entry in entries}) != len(entries):
                raise ReleaseInboxError("artifact archive has unexpected or duplicate entries")
            names = {entry.filename for entry in entries}
            wheel_names = [name for name in names if _WHEEL.fullmatch(name)]
            if len(wheel_names) != 1 or "release-manifest.json" not in names:
                raise ReleaseInboxError("artifact archive does not contain one wheel and one manifest")
            wheel_name = wheel_names[0]
            if any(entry.file_size < 0 or entry.file_size > MAX_WHEEL_BYTES for entry in entries):
                raise ReleaseInboxError("artifact archive contains an oversized entry")
            wheel_info = next(entry for entry in entries if entry.filename == wheel_name)
            manifest_info = next(entry for entry in entries if entry.filename == "release-manifest.json")
            if any(
                entry.flag_bits & 0x1 or entry.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}
                for entry in entries
            ):
                raise ReleaseInboxError("artifact archive uses an unsupported entry encoding")
            wheel = _read_zip_member(archive, wheel_info, MAX_WHEEL_BYTES)
            manifest = _read_zip_member(archive, manifest_info, MAX_MANIFEST_BYTES)
    except (OSError, RuntimeError, zipfile.BadZipFile) as exc:
        raise ReleaseInboxError("artifact archive could not be safely read") from exc
    if hashlib.sha256(manifest).hexdigest() != approval.manifest_sha256:
        raise ReleaseInboxError("release manifest digest does not match the signed approval")
    # The same pinned owner key signs the exact release-manifest bytes. Its
    # signature is checked before publication by stage_approved().
    document = _decode_canonical_object(manifest, "release manifest", MAX_MANIFEST_BYTES)
    if (
        set(document) != {"schema_version", "repository", "commit", "artifact", "attestations"}
        or type(document.get("schema_version")) is not int
        or document["schema_version"] != 1
        or document.get("repository") != INBOX_REPOSITORY
        or document.get("commit") != approval.commit
    ):
        raise ReleaseInboxError("release manifest does not match the signed approval")
    artifact = document.get("artifact")
    if (
        not isinstance(artifact, dict)
        or set(artifact) != {"id", "sha256"}
        or artifact.get("id") != wheel_name
        or artifact.get("sha256") != approval.wheel_sha256
        or hashlib.sha256(wheel).hexdigest() != approval.wheel_sha256
    ):
        raise ReleaseInboxError("wheel identity or digest does not match the signed approval")
    attestations = document.get("attestations")
    if not isinstance(attestations, dict) or set(attestations) != {"ci", "schema_migration", "backup_rollback_plan"}:
        raise ReleaseInboxError("release manifest attestations are invalid")
    ci = attestations["ci"]
    migration = attestations["schema_migration"]
    if (
        not isinstance(ci, dict)
        or set(ci) != {"run_id", "conclusion"}
        or type(ci.get("run_id")) is not int
        or ci.get("run_id") != approval.run_id
        or ci.get("conclusion") not in {"unknown", "success"}
        or not isinstance(migration, dict)
        or set(migration) != {"from", "to", "fixture_result"}
        or type(migration.get("from")) is not int
        or migration.get("from") != 4
        or type(migration.get("to")) is not int
        or migration.get("to") != 5
        or migration.get("fixture_result") != "passed"
        or attestations.get("backup_rollback_plan") != "documented"
    ):
        raise ReleaseInboxError("release manifest declarations are incomplete")
    return wheel_name, wheel, manifest


def _write_file(directory: Path, name: str, raw: bytes) -> None:
    path = directory / name
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    try:
        with os.fdopen(fd, "wb", closefd=False) as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(fd)
        os.fchmod(fd, 0o400)
    finally:
        os.close(fd)


class ReleaseInbox:
    """Verify then atomically stage one approved Actions artifact; never apply it.

    The key and paths are constructor dependencies for isolated tests. A host
    integration must source the key from its pre-installed trust anchor and
    keep this class out of MCP/worker APIs.
    """

    def __init__(
        self,
        source: ActionsArtifactSource | None,
        owner_key: Ed25519PublicKey,
        *,
        staging_root: Path = INBOX_STAGING_ROOT,
        expected_owner_uid: int = 0,
        clock=lambda: datetime.now(timezone.utc),
    ) -> None:
        self.source = source
        self.owner_key = owner_key
        self.staging_root = Path(staging_root)
        self.expected_owner_uid = expected_owner_uid
        self.clock = clock

    def stage_approved(
        self,
        ticket_bytes: bytes,
        ticket_signature: bytes,
        manifest_signature: bytes,
    ) -> Path:
        if self.source is None:
            raise ReleaseInboxError("Actions artifact source is not configured")
        approval = verify_approval_ticket(
            ticket_bytes,
            ticket_signature,
            self.owner_key,
            now=self.clock(),
        )
        if not isinstance(manifest_signature, bytes) or len(manifest_signature) != MAX_SIGNATURE_BYTES:
            raise ReleaseInboxError("manifest signature has an invalid size")
        run = _check_run_and_jobs(approval, self.source)
        metadata = self.source.get_artifact(approval.run_id, approval.artifact_id)
        _validate_artifact_metadata(approval, metadata, run, now=self.clock())

        # Download is the first call that transfers artifact bytes. It occurs
        # only after the owner ticket, exact run/attempt/jobs, and artifact
        # metadata have all passed. No token or URL is accepted by this API.
        archive_bytes = self.source.download_artifact(approval.artifact_id)
        if not isinstance(archive_bytes, bytes) or len(archive_bytes) != metadata["size_in_bytes"]:
            raise ReleaseInboxError("downloaded artifact size does not match the approved metadata")
        verify_approval_ticket(
            ticket_bytes,
            ticket_signature,
            self.owner_key,
            now=self.clock(),
        )
        wheel_name, wheel, manifest = _unpack_candidate(archive_bytes, approval)
        try:
            self.owner_key.verify(manifest_signature, manifest)
        except (InvalidSignature, ValueError, TypeError) as exc:
            raise ReleaseInboxError("release manifest signature is invalid") from exc

        root = self.staging_root
        try:
            root_info = os.lstat(root)
        except FileNotFoundError:
            raise ReleaseInboxError("artifact staging root is not provisioned") from None
        if (
            stat.S_ISLNK(root_info.st_mode)
            or not stat.S_ISDIR(root_info.st_mode)
            or root_info.st_uid != self.expected_owner_uid
            or stat.S_IMODE(root_info.st_mode) != 0o700
        ):
            raise ReleaseInboxError("artifact staging root ownership or mode is unsafe")
        parent = root.parent
        try:
            parent_info = os.lstat(parent)
        except OSError as exc:
            raise ReleaseInboxError("artifact staging parent is unavailable") from exc
        if (
            stat.S_ISLNK(parent_info.st_mode)
            or not stat.S_ISDIR(parent_info.st_mode)
            or parent_info.st_uid != self.expected_owner_uid
            or parent_info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
        ):
            raise ReleaseInboxError("artifact staging parent ownership or permissions are unsafe")
        stage_name = f"inbox-{approval.approval_id}"
        destination = root / stage_name
        if destination.exists() or destination.is_symlink():
            raise ReleaseInboxError("approval has already been staged")
        temporary = Path(tempfile.mkdtemp(prefix=".inbox-", dir=root))
        published = False
        try:
            _write_file(temporary, wheel_name, wheel)
            _write_file(temporary, "release-manifest.json", manifest)
            _write_file(temporary, "release-manifest.sig", manifest_signature)
            _write_file(temporary, "inbox-approval.json", approval.raw_ticket)
            _write_file(temporary, "inbox-approval.sig", approval.ticket_signature)
            os.chmod(temporary, 0o500)
            directory_fd = os.open(temporary, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
            os.rename(temporary, destination)
            published = True
            root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(root_fd)
            finally:
                os.close(root_fd)
        except Exception as exc:
            if published:
                raise ReleaseInboxError(
                    "artifact was published but staging directory sync failed; inspect state before retry"
                ) from exc
            with suppress(OSError):
                os.chmod(temporary, 0o700)
            shutil.rmtree(temporary, ignore_errors=True)
            raise
        return destination

    def publish_owner_finalization(
        self,
        candidate_stage: Path,
        *,
        manifest_bytes: bytes,
        manifest_signature: bytes,
        approval_bytes: bytes,
        approval_signature: bytes,
        binding_bytes: bytes,
        binding_signature: bytes,
    ) -> Path:
        """Publish a strict updater stage only with separate owner signatures.

        The signed binding carries Actions attempt data which the strict
        updater manifest/ticket schema does not model. It links the immutable
        CI candidate to the separately owner-approved final verifier package.
        This is staging only and never authorizes application by itself.
        """
        candidate_stage = Path(candidate_stage)
        if candidate_stage.parent != self.staging_root or not candidate_stage.name.startswith("inbox-"):
            raise ReleaseInboxError("candidate stage is outside the fixed inbox root")
        try:
            candidate_info = os.lstat(candidate_stage)
        except OSError as exc:
            raise ReleaseInboxError("verified candidate stage is unavailable") from exc
        if (
            stat.S_ISLNK(candidate_info.st_mode)
            or not stat.S_ISDIR(candidate_info.st_mode)
            or candidate_info.st_uid != self.expected_owner_uid
            or stat.S_IMODE(candidate_info.st_mode) != 0o500
        ):
            raise ReleaseInboxError("verified candidate stage has unsafe ownership or mode")
        candidate_ticket_raw = (candidate_stage / "inbox-approval.json").read_bytes()
        candidate_ticket_sig = (candidate_stage / "inbox-approval.sig").read_bytes()
        candidate = verify_approval_ticket(candidate_ticket_raw, candidate_ticket_sig, self.owner_key, now=self.clock())
        candidate_names = [name for name in os.listdir(candidate_stage) if _WHEEL.fullmatch(name)]
        if len(candidate_names) != 1:
            raise ReleaseInboxError("candidate stage must contain exactly one wheel")
        wheel_name = candidate_names[0]
        wheel_path = candidate_stage / wheel_name
        wheel_info = os.lstat(wheel_path)
        if stat.S_ISLNK(wheel_info.st_mode) or not stat.S_ISREG(wheel_info.st_mode):
            raise ReleaseInboxError("candidate wheel is not a regular file")
        wheel = wheel_path.read_bytes()
        if hashlib.sha256(wheel).hexdigest() != candidate.wheel_sha256:
            raise ReleaseInboxError("candidate wheel digest changed after verification")

        manifest = _decode_canonical_object(manifest_bytes, "final release manifest", MAX_MANIFEST_BYTES)
        try:
            self.owner_key.verify(manifest_signature, manifest_bytes)
        except (InvalidSignature, ValueError, TypeError) as exc:
            raise ReleaseInboxError("final release manifest signature is invalid") from exc
        artifact = manifest.get("artifact")
        attestations = manifest.get("attestations")
        ci = attestations.get("ci") if isinstance(attestations, dict) else None
        migration = attestations.get("schema_migration") if isinstance(attestations, dict) else None
        if (
            set(manifest) != {"schema_version", "repository", "commit", "artifact", "attestations"}
            or type(manifest.get("schema_version")) is not int
            or manifest.get("schema_version") != 1
            or manifest.get("repository") != INBOX_REPOSITORY
            or manifest.get("commit") != candidate.commit
            or not isinstance(artifact, dict)
            or artifact != {"id": wheel_name, "sha256": candidate.wheel_sha256}
            or not isinstance(ci, dict)
            or ci != {"run_id": candidate.run_id, "conclusion": "success"}
            or not isinstance(migration, dict)
            or migration != {"from": "4", "to": "5", "fixture_result": "passed"}
            or not isinstance(attestations.get("backup_rollback_plan"), str)
            or not attestations["backup_rollback_plan"].strip()
        ):
            raise ReleaseInboxError("final manifest does not bind the verified candidate")

        approval = _decode_canonical_object(approval_bytes, "final approval ticket", MAX_TICKET_BYTES)
        try:
            self.owner_key.verify(approval_signature, approval_bytes)
        except (InvalidSignature, ValueError, TypeError) as exc:
            raise ReleaseInboxError("final approval signature is invalid") from exc
        manifest_hash = hashlib.sha256(manifest_bytes).hexdigest()
        if (
            approval.get("approval_id") == candidate.approval_id
            or set(approval)
            != {
                "schema_version",
                "approval_id",
                "repository",
                "commit",
                "artifact_sha256",
                "manifest_sha256",
                "issued_at",
                "expires_at",
            }
            or approval.get("schema_version") != 1
            or not isinstance(approval.get("approval_id"), str)
            or not _APPROVAL_ID.fullmatch(approval["approval_id"])
            or approval.get("repository") != INBOX_REPOSITORY
            or approval.get("commit") != candidate.commit
            or approval.get("artifact_sha256") != candidate.wheel_sha256
            or approval.get("manifest_sha256") != manifest_hash
        ):
            raise ReleaseInboxError("final approval must be distinct and bind the final release")

        binding = _decode_canonical_object(binding_bytes, "release binding", MAX_TICKET_BYTES)
        try:
            self.owner_key.verify(binding_signature, binding_bytes)
        except (InvalidSignature, ValueError, TypeError) as exc:
            raise ReleaseInboxError("release binding signature is invalid") from exc
        expected_binding = {
            "schema_version": 1,
            "repository": INBOX_REPOSITORY,
            "commit": candidate.commit,
            "run_id": candidate.run_id,
            "run_attempt": candidate.run_attempt,
            "artifact_id": candidate.artifact_id,
            "archive_sha256": candidate.archive_sha256,
            "candidate_manifest_sha256": candidate.manifest_sha256,
            "candidate_approval_id": candidate.approval_id,
            "manifest_sha256": manifest_hash,
            "release_approval_id": approval.get("approval_id"),
        }
        if set(binding) != set(expected_binding) or binding != expected_binding:
            raise ReleaseInboxError("signed release binding does not match exact candidate and attempt")

        stage_name = f"release-{approval['approval_id']}"
        destination = self.staging_root / stage_name
        if destination.exists() or destination.is_symlink():
            raise ReleaseInboxError("final release has already been staged")
        temporary = Path(tempfile.mkdtemp(prefix=".release-", dir=self.staging_root))
        try:
            _write_file(temporary, wheel_name, wheel)
            _write_file(temporary, "release-manifest.json", manifest_bytes)
            _write_file(temporary, "release-manifest.sig", manifest_signature)
            _write_file(temporary, "approval-ticket.json", approval_bytes)
            _write_file(temporary, "approval-ticket.sig", approval_signature)
            os.chmod(temporary, 0o500)
            directory_fd = os.open(temporary, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
            os.rename(temporary, destination)
            root_fd = os.open(self.staging_root, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(root_fd)
            finally:
                os.close(root_fd)
        except Exception:
            with suppress(OSError):
                os.chmod(temporary, 0o700)
            shutil.rmtree(temporary, ignore_errors=True)
            raise
        return destination
