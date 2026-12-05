#!/usr/bin/env python3
"""Exercise the real packaged tar through the signed verifier and installer.

The artifact itself comes from package-candidate in the same completed CI
workflow dependency graph. Owner signatures and the CIRun object are ephemeral
fixtures used only to exercise ReleaseVerifier; they confer no release trust.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import stat
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

# Direct script execution puts `.github/scripts`, not the checkout root, on
# sys.path. Import the existing verifier/installer from this exact checkout.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from deploy.updater.update_runner import (
    APPROVAL_NAME,
    APPROVAL_SIGNATURE_NAME,
    MANIFEST_NAME,
    MANIFEST_SIGNATURE_NAME,
    CIJob,
    CIRun,
    MAX_ARTIFACT_BYTES,
    ReleaseVerifier,
    RunnerPaths,
)
from deploy.updater.apply_adapter import ZstdReleaseInstaller


REQUIRED_JOBS = ("test (3.10)", "test (3.12)", "package-candidate")
REQUIRED_BUNDLE_JOB = "bundle-install-acceptance"


class _FixtureCI:
    def __init__(self, run: CIRun):
        self.run = run

    def get_run(self, run_id: int) -> CIRun:
        if run_id != self.run.run_id:
            raise ValueError("fixture CI run id mismatch")
        return self.run


def _signed_bytes(private_key: Ed25519PrivateKey, value: dict[str, object]) -> tuple[bytes, bytes]:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return payload, private_key.sign(payload)


def _write(path: Path, payload: bytes, mode: int = 0o400) -> None:
    path.write_bytes(payload)
    path.chmod(mode)


def _remove_readonly(func, path: str, _exc_info) -> None:
    target = Path(path)
    target.parent.chmod(0o700)
    target.chmod(0o700)
    func(path)


def _sha256_file(path: Path) -> str:
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_size > MAX_ARTIFACT_BYTES:
        raise ValueError("CI bundle is not a bounded regular file")
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def accept(artifact_dir: Path, commit: str, run_id: int, attempt: int) -> None:
    os_release = Path("/etc/os-release").read_text(encoding="utf-8")
    pretty_name = next(
        (line.partition("=")[2].strip().strip('"') for line in os_release.splitlines() if line.startswith("PRETTY_NAME=")),
        "",
    )
    if (
        sys.implementation.name != "cpython"
        or sys.version_info[:2] != (3, 12)
        or platform.machine() != "x86_64"
        or not pretty_name.startswith("Ubuntu 24.04")
    ):
        raise RuntimeError("acceptance runner is outside Ubuntu 24.04 x86_64 / CPython 3.12")
    if len(commit) != 40 or any(char not in "0123456789abcdef" for char in commit):
        raise ValueError("expected a canonical exact source SHA")
    expected_name = f"jarvis-core-offline-{commit}.tar.zst"
    artifacts = list(artifact_dir.glob("*.tar.zst"))
    if len(artifacts) != 1 or artifacts[0].name != expected_name:
        raise ValueError("download did not contain exactly the expected CI tar.zst")
    artifact = artifacts[0]
    artifact.resolve(strict=True)
    evidence = json.loads((artifact_dir / "candidate-evidence.json").read_text(encoding="utf-8"))
    artifact_hash = _sha256_file(artifact)
    workflow_run = evidence.get("workflow_run", {})
    if (
        evidence.get("repository") != "Beykus-Y/Jarvis-Core"
        or evidence.get("commit") != commit
        or workflow_run.get("id") != run_id
        or workflow_run.get("attempt") != attempt
        or evidence.get("artifact") != {"id": expected_name, "sha256": artifact_hash}
    ):
        raise ValueError("candidate evidence does not bind this run, commit, and tar digest")

    uid = os.getuid()
    work = Path(tempfile.mkdtemp(prefix="jarvis-bundle-accept-", dir="/tmp"))
    work.chmod(0o700)
    try:
        stage_root = work / "stage-inbox"
        stage_root.mkdir(mode=0o700)
        stage_id = "actual_bundle_fixture"
        staged = stage_root / stage_id
        staged.mkdir(mode=0o700)
        staged_artifact = staged / expected_name
        shutil.copyfile(artifact, staged_artifact)
        staged_artifact.chmod(0o400)

        manifest = {
            "schema_version": 1,
            "repository": "Beykus-Y/Jarvis-Core",
            "commit": commit,
            "artifact": {"id": expected_name, "sha256": artifact_hash},
            "attestations": {
                "ci": {"run_id": run_id, "conclusion": "success"},
                "schema_migration": {
                    "from": "fixture-before",
                    "to": "fixture-after",
                    "fixture_result": "passed",
                },
                "backup_rollback_plan": "ephemeral test only; no live state is present",
            },
        }
        private_key = Ed25519PrivateKey.generate()
        manifest_bytes, manifest_sig = _signed_bytes(private_key, manifest)
        now = datetime.now(timezone.utc).replace(microsecond=0)
        approval = {
            "schema_version": 1,
            "approval_id": "fixture_actual_bundle_0001",
            "repository": "Beykus-Y/Jarvis-Core",
            "commit": commit,
            "artifact_sha256": artifact_hash,
            "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
            "issued_at": now.isoformat().replace("+00:00", "Z"),
            "expires_at": (now + timedelta(minutes=10)).isoformat().replace("+00:00", "Z"),
            "run_attempt": attempt,
        }
        approval_bytes, approval_sig = _signed_bytes(private_key, approval)
        _write(staged / MANIFEST_NAME, manifest_bytes)
        _write(staged / MANIFEST_SIGNATURE_NAME, manifest_sig)
        _write(staged / APPROVAL_NAME, approval_bytes)
        _write(staged / APPROVAL_SIGNATURE_NAME, approval_sig)
        staged.chmod(0o500)

        trust_root = work / "trust"
        trust_root.mkdir(mode=0o700)
        public_key = private_key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
        pinned_key = trust_root / "fixture-owner.pem"
        _write(pinned_key, public_key)
        ci = CIRun(
            run_id=run_id,
            repository="Beykus-Y/Jarvis-Core",
            workflow_name="CI",
            head_sha=commit,
            status="completed",
            conclusion="success",
            attempt=attempt,
            jobs=tuple(CIJob(name, "completed", "success") for name in (*REQUIRED_JOBS, REQUIRED_BUNDLE_JOB)),
        )
        verified = ReleaseVerifier(
            RunnerPaths(
                stage_root=stage_root,
                pinned_public_key=pinned_key,
                expected_root_uid=uid,
                expected_stage_uid=uid,
                approval_state_root=work / "approval-state",
                update_outbox_root=work / "outbox",
                github_actions_token=work / "unused-token",
            ),
            ci_client=_FixtureCI(ci),
        ).verify(stage_id)

        release_root = work / "installed-releases"
        release_root.mkdir(mode=0o700)
        installed = ZstdReleaseInstaller().install(verified, release_root)
        launcher = installed / ".venv/bin/jarvis-core"
        target_metadata = json.loads((installed / "runtime-target.json").read_text(encoding="utf-8"))
        runtime_python = shutil.which("python3.12")
        if (
            target_metadata.get("os") != "Ubuntu 24.04"
            or target_metadata.get("architecture") != "x86_64"
            or target_metadata.get("implementation") != "CPython"
            or target_metadata.get("python") != "3.12"
            or target_metadata.get("abi") != "cp312"
            or not launcher.is_file()
            or not os.access(launcher, os.X_OK)
            or runtime_python is None
        ):
            raise RuntimeError("installed bundle does not expose its fixed CLI/runtime")
        env = os.environ.copy()
        env["PATH"] = f"{Path(runtime_python).parent}:{env.get('PATH', '')}"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        result = subprocess.run(
            [str(launcher), "--help"],
            cwd=work,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
            check=False,
        )
        if result.returncode or "usage:" not in result.stdout.lower():
            raise RuntimeError("installed tar.zst CLI did not start successfully")
        print(
            json.dumps(
                {
                    "result": "passed",
                    "commit": commit,
                    "artifact_sha256": artifact_hash,
                    "installed_cli": "passed",
                    "target": "Ubuntu 24.04 x86_64 / CPython 3.12",
                    "owner_signature": "ephemeral test key only",
                    "ci_attestation": "fixture object; not release authorization",
                },
                sort_keys=True,
            )
        )
    finally:
        shutil.rmtree(work, onerror=_remove_readonly)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--artifact-dir", type=Path, required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--run-id", type=int, required=True)
    parser.add_argument("--attempt", type=int, default=int(os.environ.get("GITHUB_RUN_ATTEMPT", "1")))
    args = parser.parse_args()
    accept(args.artifact_dir, args.commit, args.run_id, args.attempt)


if __name__ == "__main__":
    main()
