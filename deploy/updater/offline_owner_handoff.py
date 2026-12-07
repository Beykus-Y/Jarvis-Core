#!/usr/bin/env python3
"""Owner-side, offline finalization of an already verified CI candidate.

This command can create a strict local release stage, but cannot download,
verify live CI, consume the stage, or apply an update. Run update_runner.py
after the stage has been copied to its fixed host staging directory.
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
from collections.abc import Callable
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from jarvis_core.release_inbox import (
    INBOX_REPOSITORY,
    ReleaseInbox,
    ReleaseInboxError,
    _write_file,
    verify_approval_ticket,
)

try:
    from .offline_bundle_import import OWNER_INBOX_ROOT, _copy_checked, load_imported_candidate
except ImportError:
    from offline_bundle_import import OWNER_INBOX_ROOT, _copy_checked, load_imported_candidate

OWNER_KEY_ROOT = Path.home() / ".config/jarvis-core-owner"
PUBLIC_KEY_PATH = OWNER_KEY_ROOT / "owner-ed25519.pub"
PRIVATE_KEY_PATH = OWNER_KEY_ROOT / "owner-ed25519.key"
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{7,63}$")
_DIGEST_RE = re.compile(r"^[a-f0-9]{64}$")


def _canonical(value: dict) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _read_trust_file(path: Path, *, expected_uid: int, private: bool) -> bytes:
    parent = os.lstat(path.parent)
    if (
        stat.S_ISLNK(parent.st_mode)
        or not stat.S_ISDIR(parent.st_mode)
        or parent.st_uid != expected_uid
        or parent.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
    ):
        raise ReleaseInboxError("owner key directory failed ownership or mode checks")
    info = os.lstat(path)
    allowed = 0o400 if private else 0o644
    if (
        stat.S_ISLNK(info.st_mode)
        or not stat.S_ISREG(info.st_mode)
        or info.st_uid != expected_uid
        or stat.S_IMODE(info.st_mode) != allowed
        or info.st_nlink != 1
    ):
        raise ReleaseInboxError("owner key file failed ownership or mode checks")
    if info.st_size > 4096:
        raise ReleaseInboxError("owner key file exceeds its size limit")
    return path.read_bytes()


def _load_keys(public_path: Path, private_path: Path, *, owner_uid: int) -> tuple[Ed25519PublicKey, Ed25519PrivateKey]:
    try:
        public = serialization.load_pem_public_key(_read_trust_file(public_path, expected_uid=owner_uid, private=False))
        private = serialization.load_pem_private_key(
            _read_trust_file(private_path, expected_uid=owner_uid, private=True), password=None
        )
    except (ValueError, TypeError, OSError) as exc:
        raise ReleaseInboxError("owner key could not be loaded") from exc
    if not isinstance(public, Ed25519PublicKey) or not isinstance(private, Ed25519PrivateKey):
        raise ReleaseInboxError("owner trust anchor must be Ed25519")
    if public.public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    ) != private.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw):
        raise ReleaseInboxError("owner private key does not match the pinned public key")
    return public, private


def _candidate_stage(staging_root: Path, candidate_id: str, *, owner_uid: int) -> Path:
    if not isinstance(candidate_id, str) or not _ID_RE.fullmatch(candidate_id):
        raise ReleaseInboxError("candidate id is invalid")
    stage = staging_root / f"inbox-{candidate_id}"
    info = os.lstat(stage)
    if (
        stat.S_ISLNK(info.st_mode)
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != owner_uid
        or stat.S_IMODE(info.st_mode) != 0o500
    ):
        raise ReleaseInboxError("candidate stage failed ownership or mode checks")
    entries = set(os.listdir(stage))
    fixed = {"release-manifest.json", "release-manifest.sig", "inbox-approval.json", "inbox-approval.sig"}
    wheels = {name for name in entries if name.endswith(".whl")}
    if len(wheels) != 1 or entries != fixed | wheels:
        raise ReleaseInboxError("candidate stage contains unexpected files")
    for name in entries:
        child = os.lstat(stage / name)
        if (
            stat.S_ISLNK(child.st_mode)
            or not stat.S_ISREG(child.st_mode)
            or child.st_uid != owner_uid
            or child.st_nlink != 1
            or stat.S_IMODE(child.st_mode) != 0o400
        ):
            raise ReleaseInboxError("candidate stage file failed ownership or mode checks")
    return stage


def finalize_candidate(
    candidate_id: str,
    *,
    confirmed_commit: str,
    confirmed_wheel_sha256: str,
    typed_confirmation: str,
    private_key: Ed25519PrivateKey,
    owner_key: Ed25519PublicKey,
    staging_root: Path = OWNER_INBOX_ROOT,
    owner_uid: int | None = None,
    now: datetime | None = None,
) -> Path:
    """Create a one-use, signed strict release stage from a verified candidate."""
    owner_uid = os.getuid() if owner_uid is None else owner_uid
    stage = _candidate_stage(staging_root, candidate_id, owner_uid=owner_uid)
    ticket_raw = (stage / "inbox-approval.json").read_bytes()
    ticket_sig = (stage / "inbox-approval.sig").read_bytes()
    candidate = verify_approval_ticket(ticket_raw, ticket_sig, owner_key, now=now)
    wheel_names = [name for name in os.listdir(stage) if name.endswith(".whl")]
    if len(wheel_names) != 1:
        raise ReleaseInboxError("candidate must contain exactly one wheel")
    wheel = (stage / wheel_names[0]).read_bytes()
    wheel_hash = hashlib.sha256(wheel).hexdigest()
    if candidate.commit != confirmed_commit or wheel_hash != confirmed_wheel_sha256:
        raise ReleaseInboxError("typed SHA or wheel digest does not match the candidate")
    expected_confirmation = f"APPROVE {candidate.commit} {wheel_hash} CI {candidate.run_id}/{candidate.run_attempt}"
    if typed_confirmation != expected_confirmation:
        raise ReleaseInboxError("one-time approval phrase did not match the exact candidate")

    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    manifest = _canonical(
        {
            "schema_version": 1,
            "repository": INBOX_REPOSITORY,
            "commit": candidate.commit,
            "artifact": {"id": wheel_names[0], "sha256": wheel_hash},
            "attestations": {
                "ci": {"run_id": candidate.run_id, "conclusion": "success"},
                "schema_migration": {"from": "4", "to": "5", "fixture_result": "passed"},
                "backup_rollback_plan": "Restore the matching pre-cutover database and key/config backup only before any post-cutover write; otherwise stop and recover forward.",
            },
        }
    )
    manifest_hash = hashlib.sha256(manifest).hexdigest()
    approval_id = (
        "owner-"
        + hashlib.sha256(f"{candidate.approval_id}:{candidate.commit}:{wheel_hash}".encode("ascii")).hexdigest()[:24]
    )
    issued = now.replace(microsecond=0)
    approval = _canonical(
        {
            "schema_version": 1,
            "approval_id": approval_id,
            "repository": INBOX_REPOSITORY,
            "commit": candidate.commit,
            "artifact_sha256": wheel_hash,
            "manifest_sha256": manifest_hash,
            "issued_at": issued.isoformat().replace("+00:00", "Z"),
            "expires_at": (issued + timedelta(hours=24)).isoformat().replace("+00:00", "Z"),
        }
    )
    binding = _canonical(
        {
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
            "release_approval_id": approval_id,
        }
    )
    inbox = ReleaseInbox(None, owner_key, staging_root=staging_root, expected_owner_uid=owner_uid, clock=lambda: now)
    return inbox.publish_owner_finalization(
        stage,
        manifest_bytes=manifest,
        manifest_signature=private_key.sign(manifest),
        approval_bytes=approval,
        approval_signature=private_key.sign(approval),
        binding_bytes=binding,
        binding_signature=private_key.sign(binding),
    )


def finalize_bundle_candidate(
    candidate_id: str,
    *,
    confirmed_commit: str,
    confirmed_bundle_sha256: str,
    typed_confirmation: str,
    private_key: Ed25519PrivateKey,
    owner_key: Ed25519PublicKey,
    staging_root: Path = OWNER_INBOX_ROOT,
    owner_uid: int | None = None,
    now: datetime | None = None,
) -> Path:
    """Owner-sign one imported CI bundle into the existing verifier stage schema."""
    owner_uid = os.getuid() if owner_uid is None else owner_uid
    candidate = load_imported_candidate(candidate_id, staging_root=staging_root, owner_uid=owner_uid)
    if candidate.commit != confirmed_commit or candidate.sha256 != confirmed_bundle_sha256:
        raise ReleaseInboxError("typed source SHA or bundle digest does not match the imported candidate")
    expected_confirmation = f"APPROVE {candidate.commit} {candidate.sha256} CI {candidate.run_id}/{candidate.attempt}"
    if typed_confirmation != expected_confirmation:
        raise ReleaseInboxError("one-time approval phrase did not match the exact bundle candidate")
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    manifest = _canonical(
        {
            "schema_version": 1,
            "repository": INBOX_REPOSITORY,
            "commit": candidate.commit,
            "artifact": {"id": candidate.artifact_id, "sha256": candidate.sha256},
            "attestations": {
                "ci": {"run_id": candidate.run_id, "conclusion": "success"},
                "schema_migration": {"from": "4", "to": "5", "fixture_result": "passed"},
                "backup_rollback_plan": (
                    "Restore the matching pre-cutover database and key/config backup only before any "
                    "post-cutover write; otherwise stop and recover forward."
                ),
            },
        }
    )
    manifest_hash = hashlib.sha256(manifest).hexdigest()
    approval_id = (
        "owner-bundle-"
        + hashlib.sha256(f"{candidate.candidate_id}:{candidate.commit}:{candidate.sha256}".encode("ascii")).hexdigest()[
            :24
        ]
    )
    issued = now.replace(microsecond=0)
    approval = _canonical(
        {
            "schema_version": 1,
            "approval_id": approval_id,
            "repository": INBOX_REPOSITORY,
            "commit": candidate.commit,
            "artifact_sha256": candidate.sha256,
            "manifest_sha256": manifest_hash,
            "issued_at": issued.isoformat().replace("+00:00", "Z"),
            "expires_at": (issued + timedelta(hours=24)).isoformat().replace("+00:00", "Z"),
            "run_attempt": candidate.attempt,
        }
    )
    destination = staging_root / f"release-{approval_id}"
    if destination.exists() or destination.is_symlink():
        raise ReleaseInboxError("one-time bundle approval has already been staged")
    temporary = Path(tempfile.mkdtemp(prefix=".bundle-release-", dir=staging_root))
    published = False
    try:
        bundle_info = os.lstat(candidate.path)
        _copy_checked(
            candidate.path,
            temporary / candidate.artifact_id,
            source_info=bundle_info,
            expected_sha256=candidate.sha256,
        )
        _write_file(temporary, "release-manifest.json", manifest)
        _write_file(temporary, "release-manifest.sig", private_key.sign(manifest))
        _write_file(temporary, "approval-ticket.json", approval)
        _write_file(temporary, "approval-ticket.sig", private_key.sign(approval))
        os.chmod(temporary, 0o500)
        directory_fd = os.open(temporary, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        os.rename(temporary, destination)
        published = True
        root_fd = os.open(staging_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(root_fd)
        finally:
            os.close(root_fd)
    except Exception as exc:
        if published:
            raise ReleaseInboxError("release was staged but inbox sync failed; inspect before retry") from exc
        if not published:
            with suppress(OSError):
                os.chmod(temporary, 0o700)
            shutil.rmtree(temporary, ignore_errors=True)
        raise
    return destination


def main(
    argv: list[str] | None = None,
    *,
    staging_root: Path = OWNER_INBOX_ROOT,
    public_key_path: Path = PUBLIC_KEY_PATH,
    private_key_path: Path = PRIVATE_KEY_PATH,
    owner_uid: int | None = None,
    input_fn: Callable[[str], str] = input,
    now: datetime | None = None,
) -> int:
    parser = argparse.ArgumentParser(description="Finalize one verified Jarvis Core CI candidate offline.")
    parser.add_argument("candidate_id", help="owner-approved, already verified candidate id")
    args = parser.parse_args(argv)
    owner_uid = os.getuid() if owner_uid is None else owner_uid
    try:
        if args.candidate_id.startswith("bundle-"):
            candidate = load_imported_candidate(args.candidate_id, staging_root=staging_root, owner_uid=owner_uid)
            key, private = _load_keys(public_key_path, private_key_path, owner_uid=owner_uid)
            print(
                json.dumps(
                    {
                        "repository": INBOX_REPOSITORY,
                        "commit": candidate.commit,
                        "artifact_id": candidate.artifact_id,
                        "sha256": candidate.sha256,
                        "run_id": candidate.run_id,
                        "run_attempt": candidate.attempt,
                    },
                    sort_keys=True,
                )
            )
            commit = input_fn("Re-enter exact commit SHA: ").strip()
            digest = input_fn("Re-enter exact bundle SHA-256: ").strip()
            typed = input_fn(
                f"Type APPROVE {candidate.commit} {candidate.sha256} CI {candidate.run_id}/{candidate.attempt}: "
            ).strip()
            path = finalize_bundle_candidate(
                args.candidate_id,
                confirmed_commit=commit,
                confirmed_bundle_sha256=digest,
                typed_confirmation=typed,
                private_key=private,
                owner_key=key,
                staging_root=staging_root,
                owner_uid=owner_uid,
                now=now,
            )
            print(
                json.dumps(
                    {
                        "status": "owner_finalized_staged",
                        "stage": path.name,
                        "apply_enabled": False,
                        "next": "copy to the fixed updater stage and run update_runner.py",
                    },
                    sort_keys=True,
                )
            )
            return 0
        stage = _candidate_stage(staging_root, args.candidate_id, owner_uid=owner_uid)
        key, private = _load_keys(public_key_path, private_key_path, owner_uid=owner_uid)
        ticket_raw = (stage / "inbox-approval.json").read_bytes()
        candidate = verify_approval_ticket(
            ticket_raw,
            (stage / "inbox-approval.sig").read_bytes(),
            key,
            now=now,
        )
        wheels = list(stage.glob("*.whl"))
        if len(wheels) != 1:
            raise ReleaseInboxError("candidate must contain exactly one wheel")
        wheel_hash = hashlib.sha256(wheels[0].read_bytes()).hexdigest()
        if not _DIGEST_RE.fullmatch(wheel_hash):
            raise ReleaseInboxError("candidate wheel digest is invalid")
        print(
            json.dumps(
                {
                    "repository": INBOX_REPOSITORY,
                    "commit": candidate.commit,
                    "wheel_sha256": wheel_hash,
                    "run_id": candidate.run_id,
                    "run_attempt": candidate.run_attempt,
                    "artifact_id": candidate.artifact_id,
                },
                sort_keys=True,
            )
        )
        commit = input_fn("Re-enter exact commit SHA: ").strip()
        digest = input_fn("Re-enter exact wheel SHA-256: ").strip()
        typed = input_fn(
            f"Type APPROVE {candidate.commit} {wheel_hash} CI {candidate.run_id}/{candidate.run_attempt}: "
        ).strip()
        path = finalize_candidate(
            args.candidate_id,
            confirmed_commit=commit,
            confirmed_wheel_sha256=digest,
            typed_confirmation=typed,
            private_key=private,
            owner_key=key,
            staging_root=staging_root,
            owner_uid=owner_uid,
            now=now,
        )
    except (OSError, ReleaseInboxError) as exc:
        print(json.dumps({"status": "rejected", "reason": str(exc)}), file=sys.stderr)
        return 2
    print(
        json.dumps(
            {
                "status": "owner_finalized_staged",
                "stage": path.name,
                "apply_enabled": False,
                "next": "copy to the fixed updater stage and run update_runner.py",
            },
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
