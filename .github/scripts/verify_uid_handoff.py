#!/usr/bin/env python3
"""Verify a sealed release stage as a different, unprivileged UID.

This test-only entry point runs as the verifier identity on an isolated
GitHub-hosted runner. GitHub CI state is deliberately a fixture; no token or
private owner key is passed to this process.
"""

from __future__ import annotations

import argparse
import json
import os
import stat
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument("runtime_root", type=Path)
parser.add_argument("owner_uid", type=int)
parser.add_argument("verifier_uid", type=int)
parser.add_argument("commit")
parser.add_argument("run_id", type=int)
parser.add_argument("attempt", type=int)
parser.add_argument("stage_root", type=Path)
parser.add_argument("valid_stage_id")
parser.add_argument("wrong_owner_stage_id")
parser.add_argument("tampered_stage_id")
parser.add_argument("pinned_key", type=Path)
parser.add_argument("owner_private_key", type=Path)
parser.add_argument("state_root", type=Path)
parser.add_argument("outbox_root", type=Path)
parser.add_argument("artifact_name")
parser.add_argument("artifact_sha256")
args = parser.parse_args()


@contextmanager
def _fixture_stage(name: str):
    """Emit a bounded stage marker and replace OS errors with safe labels."""
    print(f"uid-fixture-stage={name}", file=sys.stderr, flush=True)
    try:
        yield
    except PermissionError:
        raise SystemExit(f"uid-fixture-error=permission-denied;stage={name}") from None


if os.geteuid() != args.verifier_uid or args.owner_uid == args.verifier_uid or args.verifier_uid == 0:
    raise SystemExit("fixture was not executed under distinct unprivileged identities")

try:
    sys.path[:0] = [str(args.runtime_root / "site-packages"), str(args.runtime_root)]
    from deploy.updater.update_runner import (
        CIJob,
        CIRun,
        ReleaseVerifier,
        ReplayLedger,
        RunnerPaths,
        UpdateVerificationError,
    )
except Exception as exc:
    raise SystemExit("could not import verifier from the fixed checkout") from exc

private_key_readable = False
with _fixture_stage("owner-key-isolation"):
    try:
        args.owner_private_key.read_bytes()
        private_key_readable = True
    except PermissionError:
        pass
    except FileNotFoundError:
        # The owner directory is intentionally inaccessible to this UID.
        pass
if private_key_readable:
    raise SystemExit("verifier identity unexpectedly read the owner's private key")

expected_entries = {
    args.artifact_name,
    "release-manifest.json",
    "release-manifest.sig",
    "approval-ticket.json",
    "approval-ticket.sig",
}
valid_stage = args.stage_root / args.valid_stage_id
with _fixture_stage("stage-inventory"):
    entries = set(os.listdir(valid_stage))
    if entries != expected_entries:
        raise SystemExit("transferred stage has unexpected entries")
    if any(".key" in name or name.endswith(".pem") for name in entries):
        raise SystemExit("private key material appeared in the transferred stage")
    if valid_stage.lstat().st_uid != args.verifier_uid or stat.S_IMODE(valid_stage.lstat().st_mode) != 0o500:
        raise SystemExit("transferred stage is not verifier-owned and sealed")
    if any((valid_stage / name).lstat().st_uid != args.verifier_uid for name in expected_entries):
        raise SystemExit("transferred stage contains a file owned by another UID")


class FixtureCI:
    def __init__(self) -> None:
        self.run = CIRun(
            run_id=args.run_id,
            repository="Beykus-Y/Jarvis-Core",
            workflow_name="CI",
            head_sha=args.commit,
            status="completed",
            conclusion="success",
            attempt=args.attempt,
            jobs=tuple(
                CIJob(name, "completed", "success")
                for name in ("test (3.10)", "test (3.12)", "package-candidate", "bundle-install-acceptance")
            ),
        )

    def get_run(self, run_id: int) -> CIRun:
        if run_id != self.run.run_id:
            raise ValueError("fixture CI run id mismatch")
        return self.run


paths = RunnerPaths(
    stage_root=args.stage_root,
    pinned_public_key=args.pinned_key,
    expected_root_uid=args.verifier_uid,
    expected_stage_uid=args.verifier_uid,
    approval_state_root=args.state_root,
    update_outbox_root=args.outbox_root,
    github_actions_token=args.stage_root / "unused-token",
)
verifier = ReleaseVerifier(paths, ci_client=FixtureCI())
with _fixture_stage("release-verifier-valid-stage"):
    verified = verifier.verify(args.valid_stage_id)
if verified.artifact_sha256 != args.artifact_sha256 or verified.ci_run.attempt != args.attempt:
    raise SystemExit("verifier accepted an artifact or attempt that did not match the fixture evidence")

replay = ReplayLedger(args.state_root, owner_uid=args.verifier_uid)
consumed_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
with _fixture_stage("replay-ledger-first-consume"):
    replay.consume(verified.approval_id, consumed_at=consumed_at)
replay_rejected = False
with _fixture_stage("replay-ledger-duplicate-consume"):
    try:
        replay.consume(verified.approval_id, consumed_at=consumed_at)
    except UpdateVerificationError as exc:
        replay_rejected = "already been consumed" in str(exc)
if not replay_rejected:
    raise SystemExit("existing replay ledger did not reject a repeated approval")

wrong_owner_rejected = False
with _fixture_stage("release-verifier-wrong-owner-negative"):
    try:
        verifier.verify(args.wrong_owner_stage_id)
    except UpdateVerificationError as exc:
        wrong_owner_rejected = "unexpected owner" in str(exc)
if not wrong_owner_rejected:
    raise SystemExit("verifier did not reject a stage owned by the other UID")

tamper_rejected = False
with _fixture_stage("release-verifier-tampered-artifact-negative"):
    try:
        verifier.verify(args.tampered_stage_id)
    except UpdateVerificationError as exc:
        tamper_rejected = "artifact digest mismatch" in str(exc)
if not tamper_rejected:
    raise SystemExit("verifier did not reject a changed bundle digest")

print(
    json.dumps(
        {
            "result": "passed",
            "owner_uid": args.owner_uid,
            "verifier_uid": args.verifier_uid,
            "artifact_sha256": verified.artifact_sha256,
            "private_key_readable": private_key_readable,
            "private_key_in_stage": False,
            "wrong_owner_rejected": wrong_owner_rejected,
            "tamper_rejected": tamper_rejected,
            "replay_rejected": replay_rejected,
            "ci_client": "fixture only; no live Actions request",
        },
        sort_keys=True,
    )
)
