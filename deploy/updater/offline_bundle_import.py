#!/usr/bin/env python3
"""Import one pre-transferred CI tar.zst candidate into the owner inbox.

This fixed-path adapter is offline: it does not fetch artifacts, execute the
bundle, unpack it, or apply it. Its evidence JSON is unsigned CI metadata; the
owner must supply the exact run/attempt and digest from a trusted source and
the ReleaseVerifier later checks live Actions state.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import tempfile
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from jarvis_core.release_inbox import INBOX_REPOSITORY, ReleaseInboxError

OWNER_ROOT = Path.home() / ".local/share/jarvis-core-owner"
DROP_ROOT = OWNER_ROOT / "candidate-drop"
OWNER_INBOX_ROOT = OWNER_ROOT / "artifact-inbox"
MAX_EVIDENCE_BYTES = 16 * 1024
MAX_BUNDLE_BYTES = 2 * 1024**3
_SHA40 = re.compile(r"^[a-f0-9]{40}$")
_SHA256 = re.compile(r"^[a-f0-9]{64}$")
_BUNDLE_NAME = "jarvis-core-offline-{commit}.tar.zst"
_ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"


@dataclass(frozen=True)
class BundleCandidate:
    candidate_id: str
    commit: str
    run_id: int
    attempt: int
    artifact_id: str
    sha256: str
    path: Path
    evidence: dict[str, Any]


def _canonical_object(raw: bytes, label: str) -> dict[str, Any]:
    if not isinstance(raw, bytes) or len(raw) > MAX_EVIDENCE_BYTES:
        raise ReleaseInboxError(f"{label} is oversized")

    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in items:
            if key in result:
                raise ReleaseInboxError(f"{label} has duplicate fields")
            result[key] = value
        return result

    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=pairs)
        canonical = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
        raise ReleaseInboxError(f"{label} is malformed") from exc
    if not isinstance(value, dict) or canonical != raw:
        raise ReleaseInboxError(f"{label} is not canonical JSON")
    return value


def _check_dir(path: Path, *, owner_uid: int, mode: int) -> None:
    parent = os.lstat(path.parent)
    if (
        stat.S_ISLNK(parent.st_mode)
        or not stat.S_ISDIR(parent.st_mode)
        or parent.st_uid != owner_uid
        or parent.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
    ):
        raise ReleaseInboxError("fixed candidate parent failed ownership or mode checks")
    info = os.lstat(path)
    if (
        stat.S_ISLNK(info.st_mode)
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != owner_uid
        or stat.S_IMODE(info.st_mode) != mode
    ):
        raise ReleaseInboxError("fixed candidate directory failed ownership or mode checks")


def _regular_input(path: Path, *, owner_uid: int, max_bytes: int) -> os.stat_result:
    info = os.lstat(path)
    if (
        stat.S_ISLNK(info.st_mode)
        or not stat.S_ISREG(info.st_mode)
        or info.st_uid != owner_uid
        or info.st_nlink != 1
        or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
        or not 0 < info.st_size <= max_bytes
    ):
        raise ReleaseInboxError("fixed candidate input failed type, owner, mode, or size checks")
    return info


def _hash_file(path: Path, *, expected_info: os.stat_result, max_bytes: int) -> str:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    digest = hashlib.sha256()
    total = 0
    try:
        opened = os.fstat(fd)
        if opened.st_ino != expected_info.st_ino or opened.st_dev != expected_info.st_dev:
            raise ReleaseInboxError("candidate changed while opening")
        while chunk := os.read(fd, 1024 * 1024):
            total += len(chunk)
            if total > max_bytes:
                raise ReleaseInboxError("candidate exceeds its size limit")
            digest.update(chunk)
    finally:
        os.close(fd)
    if total != expected_info.st_size:
        raise ReleaseInboxError("candidate changed while reading")
    return digest.hexdigest()


def _read_small_file(path: Path, *, expected_info: os.stat_result, max_bytes: int) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    result = bytearray()
    try:
        opened = os.fstat(fd)
        if opened.st_ino != expected_info.st_ino or opened.st_dev != expected_info.st_dev:
            raise ReleaseInboxError("candidate evidence changed while opening")
        while chunk := os.read(fd, min(4096, max_bytes + 1 - len(result))):
            result.extend(chunk)
            if len(result) > max_bytes:
                raise ReleaseInboxError("candidate evidence exceeds its size limit")
    finally:
        os.close(fd)
    if len(result) != expected_info.st_size:
        raise ReleaseInboxError("candidate evidence changed while reading")
    return bytes(result)


def _read_zstd_magic(path: Path, *, expected_info: os.stat_result) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        opened = os.fstat(fd)
        if opened.st_ino != expected_info.st_ino or opened.st_dev != expected_info.st_dev:
            raise ReleaseInboxError("candidate changed while opening")
        if os.read(fd, len(_ZSTD_MAGIC)) != _ZSTD_MAGIC:
            raise ReleaseInboxError("candidate is not a zstd-compressed CI bundle")
    finally:
        os.close(fd)


def _validate_evidence(
    evidence: dict[str, Any], *, commit: str, run_id: int, attempt: int, bundle_name: str, digest: str
) -> None:
    if set(evidence) != {
        "schema_version",
        "kind",
        "repository",
        "commit",
        "workflow_run",
        "artifact",
        "application_wheel_sha256",
        "target",
        "runtime_lock_sha256",
        "build_tools_lock_sha256",
        "offline_install",
    }:
        raise ReleaseInboxError("candidate evidence fields do not match the CI bundle schema")
    run = evidence["workflow_run"]
    artifact = evidence["artifact"]
    target = evidence["target"]
    expected_target = {
        "os": "Ubuntu 24.04",
        "architecture": "x86_64",
        "implementation": "CPython",
        "python": "3.12",
        "abi": "cp312",
        "soabi": "cpython-312-x86_64-linux-gnu",
        "system_python": "python3.12",
    }
    if (
        type(evidence["schema_version"]) is not int
        or evidence["schema_version"] != 1
        or evidence["kind"] != "unsigned-offline-bundle-candidate"
        or evidence["repository"] != INBOX_REPOSITORY
        or evidence["commit"] != commit
        or not isinstance(run, dict)
        or set(run) != {"id", "attempt", "conclusion"}
        or type(run.get("id")) is not int
        or run["id"] != run_id
        or type(run.get("attempt")) is not int
        or run["attempt"] != attempt
        or run["conclusion"] != "unknown"
        or not isinstance(artifact, dict)
        or artifact != {"id": bundle_name, "sha256": digest}
        or target != expected_target
        or evidence["offline_install"] != "passed"
    ):
        raise ReleaseInboxError("candidate evidence does not bind the fixed repository, run, target, and bundle")
    for field in ("application_wheel_sha256", "runtime_lock_sha256", "build_tools_lock_sha256"):
        if not isinstance(evidence[field], str) or not _SHA256.fullmatch(evidence[field]):
            raise ReleaseInboxError(f"candidate evidence {field} is invalid")


def _copy_checked(source: Path, target: Path, *, source_info: os.stat_result, expected_sha256: str) -> None:
    source_fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    target_fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    digest = hashlib.sha256()
    total = 0
    try:
        opened = os.fstat(source_fd)
        if opened.st_ino != source_info.st_ino or opened.st_dev != source_info.st_dev:
            raise ReleaseInboxError("candidate changed before staging")
        while chunk := os.read(source_fd, 1024 * 1024):
            total += len(chunk)
            if total > MAX_BUNDLE_BYTES:
                raise ReleaseInboxError("candidate exceeds its size limit")
            digest.update(chunk)
            view = memoryview(chunk)
            while view:
                written = os.write(target_fd, view)
                if written <= 0:
                    raise OSError("short write while staging candidate")
                view = view[written:]
        if total != source_info.st_size or digest.hexdigest() != expected_sha256:
            raise ReleaseInboxError("candidate digest changed before publication")
        os.fsync(target_fd)
        os.fchmod(target_fd, 0o400)
    finally:
        os.close(source_fd)
        os.close(target_fd)


def import_candidate(
    commit: str,
    run_id: int,
    attempt: int,
    expected_sha256: str,
    *,
    drop_root: Path = DROP_ROOT,
    staging_root: Path = OWNER_INBOX_ROOT,
    owner_uid: int | None = None,
) -> BundleCandidate:
    """Atomically import one exact, pre-transferred CI tar.zst candidate."""
    owner_uid = os.getuid() if owner_uid is None else owner_uid
    if not isinstance(commit, str) or not _SHA40.fullmatch(commit):
        raise ReleaseInboxError("candidate commit must be an exact SHA-40")
    if type(run_id) is not int or run_id <= 0 or type(attempt) is not int or attempt <= 0:
        raise ReleaseInboxError("candidate run id and attempt must be positive integers")
    if not isinstance(expected_sha256, str) or not _SHA256.fullmatch(expected_sha256):
        raise ReleaseInboxError("expected candidate digest must be SHA-256")
    _check_dir(drop_root, owner_uid=owner_uid, mode=0o700)
    _check_dir(staging_root, owner_uid=owner_uid, mode=0o700)
    bundle_name = _BUNDLE_NAME.format(commit=commit)
    bundle_path = drop_root / bundle_name
    evidence_path = drop_root / "candidate-evidence.json"
    bundle_info = _regular_input(bundle_path, owner_uid=owner_uid, max_bytes=MAX_BUNDLE_BYTES)
    evidence_info = _regular_input(evidence_path, owner_uid=owner_uid, max_bytes=MAX_EVIDENCE_BYTES)
    _read_zstd_magic(bundle_path, expected_info=bundle_info)
    measured_digest = _hash_file(bundle_path, expected_info=bundle_info, max_bytes=MAX_BUNDLE_BYTES)
    if measured_digest != expected_sha256:
        raise ReleaseInboxError("candidate SHA-256 does not match the owner-supplied digest")
    evidence_bytes = _read_small_file(evidence_path, expected_info=evidence_info, max_bytes=MAX_EVIDENCE_BYTES)
    evidence = _canonical_object(evidence_bytes, "candidate evidence")
    _validate_evidence(
        evidence,
        commit=commit,
        run_id=run_id,
        attempt=attempt,
        bundle_name=bundle_name,
        digest=measured_digest,
    )
    candidate_id = f"bundle-{run_id}-{attempt}-{commit[:10]}-{measured_digest[:10]}"
    stage_name = f"inbox-{candidate_id}"
    destination = staging_root / stage_name
    if destination.exists() or destination.is_symlink():
        raise ReleaseInboxError("candidate bundle has already been imported")
    temporary = Path(tempfile.mkdtemp(prefix=".bundle-inbox-", dir=staging_root))
    published = False
    try:
        _copy_checked(
            bundle_path,
            temporary / bundle_name,
            source_info=bundle_info,
            expected_sha256=measured_digest,
        )
        evidence_target = temporary / "candidate-evidence.json"
        evidence_fd = os.open(
            evidence_target,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
        )
        try:
            evidence_view = memoryview(evidence_bytes)
            while evidence_view:
                written = os.write(evidence_fd, evidence_view)
                if written <= 0:
                    raise OSError("short write while staging candidate evidence")
                evidence_view = evidence_view[written:]
            os.fsync(evidence_fd)
            os.fchmod(evidence_fd, 0o400)
        finally:
            os.close(evidence_fd)
        os.chmod(temporary, 0o500)
        dir_fd = os.open(temporary, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
        os.rename(temporary, destination)
        published = True
        root_fd = os.open(staging_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(root_fd)
        finally:
            os.close(root_fd)
    except Exception as exc:
        if published:
            raise ReleaseInboxError("candidate was published but inbox sync failed; inspect before retry") from exc
        if not published:
            with suppress(OSError):
                os.chmod(temporary, 0o700)
            shutil.rmtree(temporary, ignore_errors=True)
        raise
    return BundleCandidate(
        candidate_id, commit, run_id, attempt, bundle_name, measured_digest, destination / bundle_name, evidence
    )


def load_imported_candidate(
    candidate_id: str,
    *,
    staging_root: Path = OWNER_INBOX_ROOT,
    owner_uid: int | None = None,
) -> BundleCandidate:
    """Recheck an immutable imported candidate immediately before signing."""
    owner_uid = os.getuid() if owner_uid is None else owner_uid
    if not isinstance(candidate_id, str) or not re.fullmatch(
        r"bundle-[1-9][0-9]*-[1-9][0-9]*-[a-f0-9]{10}-[a-f0-9]{10}", candidate_id
    ):
        raise ReleaseInboxError("offline bundle candidate id is invalid")
    _check_dir(staging_root, owner_uid=owner_uid, mode=0o700)
    stage = staging_root / f"inbox-{candidate_id}"
    _check_dir(stage, owner_uid=owner_uid, mode=0o500)
    entries = set(os.listdir(stage))
    evidence_path = stage / "candidate-evidence.json"
    bundle_names = {name for name in entries if name.endswith(".tar.zst")}
    if len(bundle_names) != 1 or entries != bundle_names | {"candidate-evidence.json"}:
        raise ReleaseInboxError("imported bundle stage has unexpected files")
    bundle_name = next(iter(bundle_names))
    evidence_info = _regular_input(evidence_path, owner_uid=owner_uid, max_bytes=MAX_EVIDENCE_BYTES)
    bundle_path = stage / bundle_name
    bundle_info = _regular_input(bundle_path, owner_uid=owner_uid, max_bytes=MAX_BUNDLE_BYTES)
    if stat.S_IMODE(evidence_info.st_mode) != 0o400 or stat.S_IMODE(bundle_info.st_mode) != 0o400:
        raise ReleaseInboxError("imported bundle stage is not sealed")
    evidence_bytes = _read_small_file(evidence_path, expected_info=evidence_info, max_bytes=MAX_EVIDENCE_BYTES)
    evidence = _canonical_object(evidence_bytes, "candidate evidence")
    match = re.fullmatch(r"inbox-bundle-([1-9][0-9]*)-([1-9][0-9]*)-([a-f0-9]{10})-([a-f0-9]{10})", stage.name)
    if match is None:
        raise ReleaseInboxError("imported bundle stage id is malformed")
    run_id, attempt = int(match.group(1)), int(match.group(2))
    commit = evidence.get("commit")
    if not isinstance(commit, str) or not _SHA40.fullmatch(commit) or commit[:10] != match.group(3):
        raise ReleaseInboxError("imported bundle stage commit does not match its id")
    digest = _hash_file(bundle_path, expected_info=bundle_info, max_bytes=MAX_BUNDLE_BYTES)
    if digest[:10] != match.group(4) or bundle_name != _BUNDLE_NAME.format(commit=commit):
        raise ReleaseInboxError("imported bundle stage digest does not match its id")
    _read_zstd_magic(bundle_path, expected_info=bundle_info)
    _validate_evidence(evidence, commit=commit, run_id=run_id, attempt=attempt, bundle_name=bundle_name, digest=digest)
    return BundleCandidate(candidate_id, commit, run_id, attempt, bundle_name, digest, bundle_path, evidence)


def main(
    argv: list[str] | None = None,
    *,
    drop_root: Path = DROP_ROOT,
    staging_root: Path = OWNER_INBOX_ROOT,
    owner_uid: int | None = None,
) -> int:
    parser = argparse.ArgumentParser(description="Import one pre-transferred CI offline bundle into the owner inbox.")
    parser.add_argument("commit", help="exact 40-character CI source SHA")
    parser.add_argument("run_id", type=int)
    parser.add_argument("attempt", type=int)
    parser.add_argument("sha256", help="exact bundle SHA-256 checked against trusted CI output")
    args = parser.parse_args(argv)
    try:
        candidate = import_candidate(
            args.commit,
            args.run_id,
            args.attempt,
            args.sha256,
            drop_root=drop_root,
            staging_root=staging_root,
            owner_uid=owner_uid,
        )
    except (OSError, ReleaseInboxError) as exc:
        print(json.dumps({"status": "rejected", "reason": str(exc)}, sort_keys=True), file=sys.stderr)
        return 2
    print(
        json.dumps(
            {
                "status": "candidate_imported",
                "candidate_id": candidate.candidate_id,
                "commit": candidate.commit,
                "run_id": candidate.run_id,
                "attempt": candidate.attempt,
                "artifact_id": candidate.artifact_id,
                "sha256": candidate.sha256,
                "owner_approval": "required; run and required jobs remain to be checked by ReleaseVerifier",
            },
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
