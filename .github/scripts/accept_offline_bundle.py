#!/usr/bin/env python3
"""Exercise the real packaged tar through the signed verifier and installer.

The artifact itself comes from package-candidate in the same completed CI
workflow dependency graph. Owner signatures and the CIRun object are ephemeral
fixtures used only to exercise ReleaseVerifier; they confer no release trust.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import platform
import pwd
import shutil
import stat
import subprocess
import sys
import tempfile
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

# Direct script execution puts `.github/scripts`, not the checkout root, on
# sys.path. Bind only this harness process to the exact checked-out source.
# The installed CLI below runs in a child process with PYTHONPATH removed.
CHECKOUT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(CHECKOUT_ROOT / "src"))
sys.path.insert(0, str(CHECKOUT_ROOT))

from deploy.updater.apply_adapter import ZstdReleaseInstaller  # noqa: E402
from deploy.updater.offline_bundle_import import main as import_bundle_candidate  # noqa: E402
from deploy.updater.offline_owner_handoff import main as finalize_bundle_candidate  # noqa: E402
from deploy.updater.update_runner import (  # noqa: E402
    APPROVAL_NAME,
    APPROVAL_SIGNATURE_NAME,
    MANIFEST_NAME,
    MANIFEST_SIGNATURE_NAME,
    MAX_ARTIFACT_BYTES,
    CIJob,
    CIRun,
    ReleaseVerifier,
    RunnerPaths,
)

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


def _fixture_subprocess_env() -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": "/nonexistent",
        "PYTHONDONTWRITEBYTECODE": "1",
    }


def _sudo(argv: list[str], *, timeout: int = 30) -> None:
    if not argv:
        raise ValueError("empty disposable UID fixture command")
    result = subprocess.run(
        ["sudo", "--", *argv],
        env=_fixture_subprocess_env(),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if result.returncode:
        raise RuntimeError(f"disposable UID fixture setup failed at {argv[0]}")


def _install_as_verifier(source: Path, target: Path, *, verifier_uid: int, verifier_gid: int) -> None:
    info = source.lstat()
    if (
        stat.S_ISLNK(info.st_mode)
        or not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_nlink != 1
        or stat.S_IMODE(info.st_mode) != 0o400
    ):
        raise RuntimeError("owner stage file failed type, owner, link, or mode check before handoff")
    _sudo(
        [
            "/usr/bin/install",
            "-o",
            str(verifier_uid),
            "-g",
            str(verifier_gid),
            "-m",
            "0400",
            "--",
            str(source),
            str(target),
        ],
        timeout=60,
    )


def _copy_runtime_tree(source: Path, destination: Path) -> None:
    for directory, child_dirs, filenames in os.walk(source, followlinks=False):
        for name in (*child_dirs, *filenames):
            if (Path(directory) / name).is_symlink():
                raise RuntimeError("verifier runtime source contains a symlink")
    shutil.copytree(source, destination)


def _prepare_verifier_runtime(source_root: Path) -> Path:
    """Copy the smallest import runtime from this exact checkout and venv."""
    runtime_root = source_root / "runtime"
    site_packages = runtime_root / "site-packages"
    updater = runtime_root / "deploy" / "updater"
    site_packages.mkdir(parents=True, mode=0o700)
    updater.mkdir(parents=True, mode=0o700)
    shutil.copyfile(Path(__file__).resolve().with_name("verify_uid_handoff.py"), runtime_root / "verify_uid_handoff.py")
    shutil.copyfile(CHECKOUT_ROOT / "deploy" / "updater" / "update_runner.py", updater / "update_runner.py")

    for module_name in ("cryptography", "cffi", "pycparser", "_cffi_backend"):
        spec = importlib.util.find_spec(module_name)
        if spec is None:
            raise RuntimeError("required verifier runtime dependency is unavailable")
        if spec.submodule_search_locations:
            package_source = Path(next(iter(spec.submodule_search_locations)))
            _copy_runtime_tree(package_source, site_packages / module_name)
        elif spec.origin and spec.origin not in {"built-in", "frozen"}:
            source_file = Path(spec.origin)
            if source_file.is_symlink() or not source_file.is_file():
                raise RuntimeError("verifier runtime dependency is not a regular file")
            shutil.copyfile(source_file, site_packages / source_file.name)
        else:
            raise RuntimeError("verifier runtime dependency has no copyable source")

    # manylinux wheels may keep their bundled OpenSSL libraries beside the
    # cryptography package. Copy only that dependency directory if present.
    crypto_spec = importlib.util.find_spec("cryptography")
    if crypto_spec is None or not crypto_spec.submodule_search_locations:
        raise RuntimeError("cryptography runtime location is unavailable")
    crypto_parent = Path(next(iter(crypto_spec.submodule_search_locations))).parent
    bundled_libs = crypto_parent / "cryptography.libs"
    if bundled_libs.exists():
        if bundled_libs.is_symlink() or not bundled_libs.is_dir():
            raise RuntimeError("cryptography runtime library directory is invalid")
        _copy_runtime_tree(bundled_libs, site_packages / "cryptography.libs")
    return runtime_root


def _safe_verifier_failure_diagnostic(stderr: str) -> str:
    """Map child stderr to a fixed diagnostic without echoing paths or payloads."""
    allowed_markers = (
        ("unknown user", "sudo-identity-not-resolved"),
        ("unknown uid", "sudo-identity-not-resolved"),
        ("a password is required", "sudo-noninteractive-auth-failed"),
        ("permission denied", "verifier-filesystem-access-denied"),
        ("could not import verifier", "verifier-import-failed"),
        ("fixture was not executed under distinct unprivileged identities", "uid-assertion-failed"),
        ("owner's private key", "private-key-isolation-failed"),
        ("transferred stage", "stage-integrity-check-failed"),
        ("artifact digest mismatch", "artifact-digest-rejected"),
        ("unexpected owner", "wrong-owner-rejected"),
        ("already been consumed", "replay-rejected"),
    )
    normalized = stderr.lower()
    fixture_stages = {
        "owner-key-isolation",
        "stage-inventory",
        "release-verifier-valid-stage",
        "replay-ledger-first-consume",
        "replay-ledger-duplicate-consume",
        "release-verifier-wrong-owner-negative",
        "release-verifier-tampered-artifact-negative",
    }
    for stage in sorted(fixture_stages):
        if f"uid-fixture-error=permission-denied;stage={stage}" in normalized:
            return f"permission-denied:{stage}"
        if f"uid-fixture-error=verification-rejected;stage={stage}" in normalized:
            return f"verification-rejected:{stage}"
    for marker, diagnostic in allowed_markers:
        if marker in normalized:
            return diagnostic
    return "unclassified-child-failure"


def _exercise_cross_uid_handoff(
    *,
    owner_stage: Path,
    stage_id: str,
    artifact_name: str,
    public_key_path: Path,
    private_key_path: Path,
    commit: str,
    run_id: int,
    attempt: int,
    artifact_sha256: str,
) -> dict[str, object]:
    if (
        os.environ.get("GITHUB_ACTIONS") != "true"
        or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"
        or os.geteuid() == 0
        or shutil.which("sudo") is None
    ):
        raise RuntimeError("cross-UID release-stage acceptance requires an unprivileged GitHub-hosted runner")
    verifier = pwd.getpwnam("nobody")
    owner_uid = os.getuid()
    if verifier.pw_uid == owner_uid or verifier.pw_uid == 0:
        raise RuntimeError("disposable verifier identity is not distinct from the owner")

    expected_entries = {
        artifact_name,
        MANIFEST_NAME,
        MANIFEST_SIGNATURE_NAME,
        APPROVAL_NAME,
        APPROVAL_SIGNATURE_NAME,
    }
    owner_stage_info = owner_stage.lstat()
    if (
        stat.S_ISLNK(owner_stage_info.st_mode)
        or not stat.S_ISDIR(owner_stage_info.st_mode)
        or owner_stage_info.st_uid != owner_uid
        or stat.S_IMODE(owner_stage_info.st_mode) != 0o500
        or set(os.listdir(owner_stage)) != expected_entries
    ):
        raise RuntimeError("owner stage is not the expected sealed release")

    verifier_root = Path(tempfile.mkdtemp(prefix="jarvis-uid-verifier-", dir="/tmp"))
    verifier_root.chmod(0o700)
    runtime_source = Path(tempfile.mkdtemp(prefix="jarvis-uid-runtime-", dir="/tmp"))
    runtime_source.chmod(0o700)
    try:
        source_runtime = _prepare_verifier_runtime(runtime_source)
        _sudo(["/bin/chown", f"{verifier.pw_uid}:{verifier.pw_gid}", str(verifier_root)])
        _sudo(["/bin/chmod", "0700", str(verifier_root)])
        stage_root = verifier_root / "stages"
        trust_root = verifier_root / "trust"
        state_root = verifier_root / "approval-state"
        outbox_root = verifier_root / "outbox"
        runtime_root = verifier_root / "runtime"
        for directory in (stage_root, trust_root, state_root, outbox_root, runtime_root):
            _sudo(
                [
                    "/usr/bin/install",
                    "-d",
                    "-o",
                    str(verifier.pw_uid),
                    "-g",
                    str(verifier.pw_gid),
                    "-m",
                    "0700",
                    str(directory),
                ]
            )
        _sudo(["/usr/bin/cp", "-a", f"{source_runtime}/.", str(runtime_root)])
        _sudo(["/bin/chown", "-R", f"{verifier.pw_uid}:{verifier.pw_gid}", str(runtime_root)])
        _sudo(["/usr/bin/find", str(runtime_root), "-type", "d", "-exec", "/bin/chmod", "0555", "{}", "+"])
        _sudo(["/usr/bin/find", str(runtime_root), "-type", "f", "-exec", "/bin/chmod", "0444", "{}", "+"])
        pinned_key = trust_root / "owner-public.pem"
        _sudo(
            [
                "/usr/bin/install",
                "-o",
                str(verifier.pw_uid),
                "-g",
                str(verifier.pw_gid),
                "-m",
                "0400",
                "--",
                str(public_key_path),
                str(pinned_key),
            ]
        )

        valid_stage = stage_root / stage_id
        _sudo(
            [
                "/usr/bin/install",
                "-d",
                "-o",
                str(verifier.pw_uid),
                "-g",
                str(verifier.pw_gid),
                "-m",
                "0700",
                str(valid_stage),
            ]
        )
        for name in sorted(expected_entries):
            _install_as_verifier(
                owner_stage / name,
                valid_stage / name,
                verifier_uid=verifier.pw_uid,
                verifier_gid=verifier.pw_gid,
            )
        _sudo(["/bin/chmod", "0500", str(valid_stage)])

        # An accessible but wrong-owner directory must be refused before any
        # artifact is read. This is a negative filesystem-boundary case.
        wrong_owner_id = f"{stage_id}_wrong"
        wrong_owner_stage = stage_root / wrong_owner_id
        _sudo(
            [
                "/usr/bin/install",
                "-d",
                "-o",
                str(owner_uid),
                "-g",
                str(os.getgid()),
                "-m",
                "0500",
                str(wrong_owner_stage),
            ]
        )

        # Retain the genuine signed manifest/ticket but substitute a changed
        # tar byte. The pinned verifier must reject the measured digest.
        tampered_id = f"{stage_id}_tamper"
        tampered_stage = stage_root / tampered_id
        _sudo(
            [
                "/usr/bin/install",
                "-d",
                "-o",
                str(verifier.pw_uid),
                "-g",
                str(verifier.pw_gid),
                "-m",
                "0700",
                str(tampered_stage),
            ]
        )
        for name in sorted(expected_entries):
            _install_as_verifier(
                owner_stage / name,
                tampered_stage / name,
                verifier_uid=verifier.pw_uid,
                verifier_gid=verifier.pw_gid,
            )
        tampered_artifact = tampered_stage / artifact_name
        _sudo(["/bin/chmod", "0600", str(tampered_artifact)])
        _sudo(
            [
                sys.executable,
                "-c",
                "from pathlib import Path; import sys; p=Path(sys.argv[1]); p.open('ab').write(b'uid-handoff-tamper')",
                str(tampered_artifact),
            ]
        )
        _sudo(["/bin/chmod", "0400", str(tampered_artifact)])
        _sudo(["/bin/chmod", "0500", str(tampered_stage)])

        verifier_script = runtime_root / "verify_uid_handoff.py"
        python_runtime = Path(sys.base_prefix) / "bin" / "python3"
        preflight_code = (
            "import importlib, os, pathlib, sys; "
            "root=pathlib.Path(sys.argv[1]); uid=int(sys.argv[2]); "
            "assert os.geteuid()==uid; "
            "sys.path[:0]=[str(root/'site-packages'),str(root)]; "
            "[(root/p).read_bytes() for p in ('verify_uid_handoff.py','deploy/updater/update_runner.py')]; "
            "importlib.import_module('cryptography'); "
            "importlib.import_module('deploy.updater.update_runner'); "
            "print('verifier-runtime-preflight=passed')"
        )
        preflight = subprocess.run(
            [
                "sudo",
                "-u",
                f"#{verifier.pw_uid}",
                "--",
                str(python_runtime),
                "-I",
                "-c",
                preflight_code,
                str(runtime_root),
                str(verifier.pw_uid),
            ],
            # The parent runner UID cannot chdir into this verifier-owned
            # 0700 directory. Start at neutral /tmp; sudo changes UID before
            # the child opens any verifier-private runtime or stage path.
            cwd="/tmp",
            env=_fixture_subprocess_env(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if preflight.returncode or "verifier-runtime-preflight=passed" not in preflight.stdout:
            raise RuntimeError("separate-UID verifier runtime preflight failed: stage=runtime-preflight")
        result = subprocess.run(
            [
                "sudo",
                "-u",
                f"#{verifier.pw_uid}",
                "--",
                str(python_runtime),
                "-I",
                str(verifier_script),
                str(runtime_root),
                str(owner_uid),
                str(verifier.pw_uid),
                commit,
                str(run_id),
                str(attempt),
                str(stage_root),
                stage_id,
                wrong_owner_id,
                tampered_id,
                str(pinned_key),
                str(private_key_path),
                str(state_root),
                str(outbox_root),
                artifact_name,
                artifact_sha256,
            ],
            # Keep the parent at a traversable cwd; the verifier UID owns and
            # can access the closed workspace paths passed on argv.
            cwd="/tmp",
            env=_fixture_subprocess_env(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if result.returncode:
            diagnostic = _safe_verifier_failure_diagnostic(result.stderr)
            raise RuntimeError(
                "separate-UID ReleaseVerifier fixture failed: "
                f"stage=child-verifier; exit={result.returncode}; diagnostic={diagnostic}"
            )
        try:
            outcome = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise RuntimeError("separate-UID verifier returned malformed fixture evidence") from exc
        if (
            outcome.get("result") != "passed"
            or outcome.get("owner_uid") != owner_uid
            or outcome.get("verifier_uid") != verifier.pw_uid
            or outcome.get("private_key_readable") is not False
            or outcome.get("private_key_in_stage") is not False
            or outcome.get("wrong_owner_rejected") is not True
            or outcome.get("tamper_rejected") is not True
            or outcome.get("replay_rejected") is not True
        ):
            raise RuntimeError("separate-UID trust-boundary assertions failed")
        return outcome
    finally:
        _sudo(["/bin/rm", "-rf", "--", str(verifier_root)], timeout=30)
        shutil.rmtree(runtime_source, ignore_errors=True)


def _exercise_owner_handoff(
    artifact_dir: Path,
    commit: str,
    run_id: int,
    attempt: int,
    *,
    cross_uid: bool = False,
) -> dict[str, object]:
    """Exercise the two existing offline components against this run's bundle.

    Owner trust and CI state here are temporary fixtures. The real workflow
    artifact/evidence are inputs, but this test does not authorize a release.
    """
    expected_name = f"jarvis-core-offline-{commit}.tar.zst"
    artifact = artifact_dir / expected_name
    digest = _sha256_file(artifact)
    work = Path(tempfile.mkdtemp(prefix="jarvis-owner-handoff-", dir="/tmp"))
    work.chmod(0o700)
    try:
        drop, inbox, keys = (work / name for name in ("drop", "inbox", "keys"))
        for path in (drop, inbox, keys):
            path.mkdir(mode=0o700)
        shutil.copyfile(artifact, drop / expected_name)
        shutil.copyfile(artifact_dir / "candidate-evidence.json", drop / "candidate-evidence.json")
        (drop / expected_name).chmod(0o400)
        (drop / "candidate-evidence.json").chmod(0o400)

        key = Ed25519PrivateKey.generate()
        public_path, private_path = keys / "owner.pub", keys / "owner.key"
        _write(
            public_path,
            key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo),
            0o644,
        )
        _write(
            private_path,
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            ),
            0o400,
        )

        output = StringIO()
        with redirect_stdout(output):
            imported = import_bundle_candidate(
                [commit, str(run_id), str(attempt), digest],
                drop_root=drop,
                staging_root=inbox,
                owner_uid=os.getuid(),
            )
        if imported != 0:
            raise RuntimeError("offline bundle importer rejected the current run artifact")
        candidate_id = json.loads(output.getvalue())["candidate_id"]
        confirmations = iter([commit, digest, f"APPROVE {commit} {digest} CI {run_id}/{attempt}"])
        output = StringIO()
        with redirect_stdout(output):
            finalized = finalize_bundle_candidate(
                [candidate_id],
                staging_root=inbox,
                public_key_path=public_path,
                private_key_path=private_path,
                owner_uid=os.getuid(),
                input_fn=lambda _prompt: next(confirmations),
            )
        if finalized != 0:
            raise RuntimeError("offline owner handoff rejected the current run artifact")
        stage_id = json.loads(output.getvalue().splitlines()[-1])["stage"]

        uid_handoff = None
        if cross_uid:
            uid_handoff = _exercise_cross_uid_handoff(
                owner_stage=inbox / stage_id,
                stage_id=stage_id,
                artifact_name=expected_name,
                public_key_path=public_path,
                private_key_path=private_path,
                commit=commit,
                run_id=run_id,
                attempt=attempt,
                artifact_sha256=digest,
            )

        pinned_key = work / "pinned-owner.pub"
        _write(pinned_key, public_path.read_bytes(), 0o400)
        ci_run = CIRun(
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
                stage_root=inbox,
                pinned_public_key=pinned_key,
                expected_root_uid=os.getuid(),
                expected_stage_uid=os.getuid(),
                approval_state_root=work / "approval-state",
                update_outbox_root=work / "outbox",
                github_actions_token=work / "unused-token",
            ),
            ci_client=_FixtureCI(ci_run),
        ).verify(stage_id)
        return {
            "result": "passed",
            "artifact_sha256": verified.artifact_sha256,
            "candidate_id": candidate_id,
            "stage_id": stage_id,
            "owner_key": "ephemeral fixture only",
            "ci_client": "fixture only; no live Actions request",
            "apply_enabled": False,
            "cross_uid_handoff": uid_handoff,
        }
    finally:
        shutil.rmtree(work, onerror=_remove_readonly)


def accept(artifact_dir: Path, commit: str, run_id: int, attempt: int) -> None:
    os_release = Path("/etc/os-release").read_text(encoding="utf-8")
    pretty_name = next(
        (
            line.partition("=")[2].strip().strip('"')
            for line in os_release.splitlines()
            if line.startswith("PRETTY_NAME=")
        ),
        "",
    )
    if (
        sys.implementation.name != "cpython"
        or sys.version_info[:2] != (3, 10)
        or platform.machine() != "x86_64"
        or not pretty_name.startswith("Ubuntu 22.04")
    ):
        raise RuntimeError("acceptance runner is outside Ubuntu 22.04 x86_64 / CPython 3.10")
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
        runtime_python = shutil.which("python3.10")
        if (
            target_metadata.get("os") != "Ubuntu 22.04"
            or target_metadata.get("architecture") != "x86_64"
            or target_metadata.get("implementation") != "CPython"
            or target_metadata.get("python") != "3.10"
            or target_metadata.get("abi") != "cp310"
            or not launcher.is_file()
            or not os.access(launcher, os.X_OK)
            or runtime_python is None
        ):
            raise RuntimeError("installed bundle does not expose its fixed CLI/runtime")
        env = os.environ.copy()
        env.pop("PYTHONPATH", None)
        env["PATH"] = f"{Path(runtime_python).parent}:{env.get('PATH', '')}"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        result = subprocess.run(
            [str(launcher), "--help"],
            cwd=work,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if result.returncode or "usage:" not in result.stdout.lower():
            raise RuntimeError("installed tar.zst CLI did not start successfully")
        print(
            json.dumps(
                {
                    "owner_handoff_bridge": _exercise_owner_handoff(
                        artifact_dir, commit, run_id, attempt, cross_uid=True
                    )
                },
                sort_keys=True,
            )
        )
        print(
            json.dumps(
                {
                    "result": "passed",
                    "commit": commit,
                    "artifact_sha256": artifact_hash,
                    "installed_cli": "passed",
                    "target": "Ubuntu 22.04 x86_64 / CPython 3.10",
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
