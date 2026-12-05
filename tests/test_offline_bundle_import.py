from __future__ import annotations

import hashlib
import io
import json
import os
import runpy
import stat
import subprocess
import sys
import tarfile
from datetime import datetime, timezone
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deploy/updater"))

from deploy.updater.offline_bundle_import import (
    import_candidate,
    load_imported_candidate,
)  # noqa: E402
from deploy.updater.offline_bundle_import import (
    main as import_main,
)
from deploy.updater.offline_owner_handoff import main as owner_main  # noqa: E402
from jarvis_core.release_inbox import INBOX_REPOSITORY  # noqa: E402

COMMIT = "a" * 40
RUN_ID = 72001
ATTEMPT = 2
BUNDLE_NAME = f"jarvis-core-offline-{COMMIT}.tar.zst"
NOW = datetime.now(timezone.utc).replace(microsecond=0)
TARGET = {
    "os": "Ubuntu 22.04",
    "architecture": "x86_64",
    "implementation": "CPython",
    "python": "3.10",
    "abi": "cp310",
    "soabi": "cpython-310-x86_64-linux-gnu",
    "system_python": "python3.10",
}
RUNTIME_REQUIREMENTS = b"fixture-runtime==1.0\n"
APP_WHEEL = b"fixture app wheel bytes"
RUNTIME_WHEEL = b"fixture runtime wheel bytes"


def canonical(value: dict) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _candidate_bundle() -> bytes:
    payload = io.BytesIO()
    content = {
        ".venv/bin/python": b"fixture interpreter placeholder\n",
        ".venv/bin/jarvis-core": b"#!/bin/sh\nexit 0\n",
        ".venv/pyvenv.cfg": b"home = /usr/bin\nversion = 3.12.0\n",
        "src/jarvis_core/__init__.py": b"\n",
        "runtime-target.json": canonical(TARGET),
        "wheelhouse/runtime-requirements.txt": RUNTIME_REQUIREMENTS,
        "wheelhouse/app-wheel-requirements.txt": b"jarvis-core==0.2.0\n",
        "wheelhouse/cryptography-44.0.3-cp39-abi3-manylinux_2_34_x86_64.whl": RUNTIME_WHEEL,
        "wheelhouse/jarvis_core-0.2.0-py3-none-any.whl": APP_WHEEL,
    }
    directories = {
        "release/",
        "release/.venv/",
        "release/.venv/bin/",
        "release/src/",
        "release/src/jarvis_core/",
        "release/wheelhouse/",
    }
    with tarfile.open(fileobj=payload, mode="w", format=tarfile.USTAR_FORMAT) as archive:
        for name in sorted(directories):
            info = tarfile.TarInfo(name)
            info.type = tarfile.DIRTYPE
            info.mode = 0o755
            archive.addfile(info)
        for relative, data in sorted(content.items()):
            info = tarfile.TarInfo(f"release/{relative}")
            info.size = len(data)
            info.mode = 0o755 if relative.endswith("jarvis-core") else 0o644
            archive.addfile(info, io.BytesIO(data))
    compressed = subprocess.run(
        ["/usr/bin/zstd", "-q", "-c"], input=payload.getvalue(), capture_output=True, check=True
    )
    return compressed.stdout


def _evidence(bundle_sha: str) -> bytes:
    return canonical(
        {
            "schema_version": 1,
            "kind": "unsigned-offline-bundle-candidate",
            "repository": INBOX_REPOSITORY,
            "commit": COMMIT,
            "workflow_run": {"id": RUN_ID, "attempt": ATTEMPT, "conclusion": "unknown"},
            "artifact": {"id": BUNDLE_NAME, "sha256": bundle_sha},
            "application_wheel_sha256": hashlib.sha256(APP_WHEEL).hexdigest(),
            "target": TARGET,
            "runtime_lock_sha256": hashlib.sha256(RUNTIME_REQUIREMENTS).hexdigest(),
            "build_tools_lock_sha256": hashlib.sha256(b"fixture build tools lock").hexdigest(),
            "offline_install": "passed",
        }
    )


def _stage_input(tmp_path: Path) -> tuple[Path, Path, Path, bytes, str]:
    drop_root = tmp_path / "candidate-drop"
    inbox_root = tmp_path / "artifact-inbox"
    keys = tmp_path / "owner-keys"
    for path in (drop_root, inbox_root, keys):
        path.mkdir(mode=0o700)
        path.chmod(0o700)
    bundle = _candidate_bundle()
    digest = hashlib.sha256(bundle).hexdigest()
    bundle_path = drop_root / BUNDLE_NAME
    evidence_path = drop_root / "candidate-evidence.json"
    bundle_path.write_bytes(bundle)
    evidence_path.write_bytes(_evidence(digest))
    bundle_path.chmod(0o400)
    evidence_path.chmod(0o400)
    private = Ed25519PrivateKey.generate()
    public_path = keys / "owner.pub"
    private_path = keys / "owner.key"
    public_path.write_bytes(
        private.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    )
    private_path.write_bytes(
        private.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    public_path.chmod(0o644)
    private_path.chmod(0o400)
    return drop_root, inbox_root, keys, bundle, digest


def _verifier_module():
    return runpy.run_path(str(Path(__file__).resolve().parents[1] / "deploy/updater/update_runner.py"))


def test_ci_tar_zst_import_owner_finalize_and_strict_verifier_round_trip(tmp_path, capsys):
    drop, inbox, keys, bundle, digest = _stage_input(tmp_path)
    assert import_main([COMMIT, str(RUN_ID), str(ATTEMPT), digest], drop_root=drop, staging_root=inbox) == 0
    import_result = json.loads(capsys.readouterr().out)
    candidate_id = import_result["candidate_id"]
    candidate = load_imported_candidate(candidate_id, staging_root=inbox)
    assert candidate.candidate_id == candidate_id
    assert candidate.path.read_bytes() == bundle
    assert stat.S_IMODE(candidate.path.stat().st_mode) == 0o400

    commit, run_id, attempt = COMMIT, RUN_ID, ATTEMPT
    confirmations = iter(
        [
            commit,
            digest,
            f"APPROVE {commit} {digest} CI {run_id}/{attempt}",
        ]
    )
    assert (
        owner_main(
            [candidate_id],
            staging_root=inbox,
            public_key_path=keys / "owner.pub",
            private_key_path=keys / "owner.key",
            input_fn=lambda _prompt: next(confirmations),
            now=NOW,
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert result["apply_enabled"] is False
    stage_id = result["stage"]

    runner = _verifier_module()
    key_dir, state, outbox = (tmp_path / name for name in ("pinned", "state", "outbox"))
    for path in (key_dir, state, outbox):
        path.mkdir(mode=0o700)
    pinned = key_dir / "owner.pub"
    pinned.write_bytes((keys / "owner.pub").read_bytes())
    pinned.chmod(0o400)
    ci_run = runner["CIRun"](
        run_id,
        INBOX_REPOSITORY,
        "CI",
        commit,
        "completed",
        "success",
        attempt,
        tuple(
            runner["CIJob"](name, "completed", "success")
            for name in (
                "test (3.10)",
                "test (3.12)",
                "package-candidate",
                "bundle-install-acceptance",
            )
        ),
    )

    class FixtureCI:
        def get_run(self, queried_run_id):
            assert queried_run_id == run_id
            return ci_run

    paths = runner["RunnerPaths"](inbox, pinned, os.geteuid(), os.geteuid(), state, outbox, tmp_path / "unused")
    verified = runner["ReleaseVerifier"](paths, clock=lambda: NOW, ci_client=FixtureCI()).verify(stage_id)
    assert verified.commit == commit
    assert verified.artifact_id == BUNDLE_NAME
    assert verified.artifact_sha256 == digest
    assert verified.ci_run.attempt == attempt
    assert verified.artifact_path.read_bytes() == bundle


def test_existing_bundle_acceptance_bridges_candidate_to_owner_verifier(tmp_path):
    drop, _inbox, _keys, _bundle, digest = _stage_input(tmp_path)
    accept_script = Path(__file__).resolve().parents[1] / ".github/scripts/accept_offline_bundle.py"
    bridge = runpy.run_path(str(accept_script))["_exercise_owner_handoff"]

    result = bridge(drop, COMMIT, RUN_ID, ATTEMPT)

    assert result["result"] == "passed"
    assert result["artifact_sha256"] == digest
    assert result["owner_key"] == "ephemeral fixture only"
    assert result["ci_client"] == "fixture only; no live Actions request"
    assert result["apply_enabled"] is False


def test_import_rejects_wrong_digest_sha_and_replay_without_publishing(tmp_path, capsys):
    drop, inbox, _keys, _bundle, digest = _stage_input(tmp_path)
    assert import_main([COMMIT, str(RUN_ID), str(ATTEMPT), "0" * 64], drop_root=drop, staging_root=inbox) == 2
    assert not list(inbox.glob("inbox-*"))

    wrong_commit = "b" * 40
    (drop / BUNDLE_NAME).rename(drop / f"jarvis-core-offline-{wrong_commit}.tar.zst")
    assert import_main([wrong_commit, str(RUN_ID), str(ATTEMPT), digest], drop_root=drop, staging_root=inbox) == 2
    assert not list(inbox.glob("inbox-*"))

    (drop / f"jarvis-core-offline-{wrong_commit}.tar.zst").rename(drop / BUNDLE_NAME)
    assert import_main([COMMIT, str(RUN_ID), str(ATTEMPT), digest], drop_root=drop, staging_root=inbox) == 0
    capsys.readouterr()
    assert import_main([COMMIT, str(RUN_ID), str(ATTEMPT), digest], drop_root=drop, staging_root=inbox) == 2
    assert len(list(inbox.glob("inbox-*"))) == 1


def test_bundle_verifier_requires_exact_attempt_and_acceptance_job(tmp_path):
    # The positive complete path is covered above; this fixture directly proves
    # the bundle-only CI gate fails closed for a missing acceptance job.
    drop, inbox, keys, _bundle, digest = _stage_input(tmp_path)
    candidate = import_candidate(COMMIT, RUN_ID, ATTEMPT, digest, drop_root=drop, staging_root=inbox)
    confirmations = iter([COMMIT, digest, f"APPROVE {COMMIT} {digest} CI {RUN_ID}/{ATTEMPT}"])
    assert (
        owner_main(
            [candidate.candidate_id],
            staging_root=inbox,
            public_key_path=keys / "owner.pub",
            private_key_path=keys / "owner.key",
            input_fn=lambda _prompt: next(confirmations),
            now=NOW,
        )
        == 0
    )
    stage_id = next(path.name for path in inbox.glob("release-*"))
    runner = _verifier_module()
    key_dir, state, outbox = (tmp_path / name for name in ("pinned", "state", "outbox"))
    for path in (key_dir, state, outbox):
        path.mkdir(mode=0o700)
    pinned = key_dir / "owner.pub"
    pinned.write_bytes((keys / "owner.pub").read_bytes())
    pinned.chmod(0o400)
    jobs = tuple(
        runner["CIJob"](name, "completed", "success") for name in ("test (3.10)", "test (3.12)", "package-candidate")
    )
    ci_run = runner["CIRun"](RUN_ID, INBOX_REPOSITORY, "CI", COMMIT, "completed", "success", ATTEMPT, jobs)

    class FixtureCI:
        def get_run(self, queried_run_id):
            return ci_run

    paths = runner["RunnerPaths"](inbox, pinned, os.geteuid(), os.geteuid(), state, outbox, tmp_path / "unused")
    wrong_attempt_run = runner["CIRun"](
        RUN_ID,
        INBOX_REPOSITORY,
        "CI",
        COMMIT,
        "completed",
        "success",
        ATTEMPT + 1,
        jobs,
    )

    class WrongAttemptCI:
        def get_run(self, queried_run_id):
            return wrong_attempt_run

    with pytest.raises(runner["UpdateVerificationError"], match="bundle approval attempt"):
        runner["ReleaseVerifier"](paths, clock=lambda: NOW, ci_client=WrongAttemptCI()).verify(stage_id)

    with pytest.raises(runner["UpdateVerificationError"], match="bundle CI install acceptance job"):
        runner["ReleaseVerifier"](paths, clock=lambda: NOW, ci_client=FixtureCI()).verify(stage_id)
