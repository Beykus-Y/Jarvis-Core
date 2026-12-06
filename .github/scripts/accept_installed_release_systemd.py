"""Disposable hosted acceptance for the real CI app and updater bundles.

This harness verifies same-run artifact SHA metadata and then uses the regular
offline installer to populate fixed, disposable runner paths. CI metadata is
still unsigned/in-progress evidence and the owner key is not provisioned here.
"""

from __future__ import annotations

import argparse
import grp
import hashlib
import json
import os
import pwd
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]

from deploy.updater.apply_adapter import (  # noqa: E402
    EXPECTED_UNIT_COMMANDS,
    ZstdReleaseInstaller,  # noqa: E402
    validate_fixed_unit_text,
)
from deploy.updater.update_runner import CIRun, VerifiedRelease  # noqa: E402

APP_CANDIDATE_ARTIFACT = "jarvis-core-offline-{commit}.tar.zst"
UPDATER_CANDIDATE_ARTIFACT = "jarvis-core-updater-runtime-{commit}.tar.zst"
UPDATER_MODULES = (
    "apply_adapter.py",
    "auto_updater.py",
    "bootstrap_install.py",
    "offline_bundle_import.py",
    "offline_owner_handoff.py",
    "operator_config.py",
    "update_event_bridge.py",
    "update_runner.py",
)
APP_RELEASE_ROOT = Path("/opt/jarvis-core-releases")
APP_CURRENT = Path("/opt/jarvis-core-current")
UPDATER_RELEASE_ROOT = Path("/opt/jarvis-core-updater/releases")
APP_CONFIG = Path("/etc/jarvis-core/jarvis.env")
WORKER_CONFIG = Path("/etc/jarvis-worker/worker.env")
FAKE_OPENCODE = Path("/usr/local/bin/jarvis-acceptance-opencode")
UNITS = (
    "jarvis-core.service",
    "jarvis-core-supervisor.service",
    "jarvis-core-worker.service",
)
UNIT_FILES = {
    "jarvis-core.service": ROOT / "deploy/systemd/jarvis-core.service.example",
    "jarvis-core-supervisor.service": ROOT / "deploy/systemd/jarvis-core-supervisor.service.example",
    "jarvis-core-worker.service": ROOT / "deploy/systemd/jarvis-core-worker.service.example",
}
TEST_PASSWORD = "disposable-actions-runner-password-only"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _read_json(path: Path) -> dict:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise RuntimeError(f"fixture metadata is not an object: {path.name}")
    return value


def _require_regular(path: Path) -> None:
    info = path.lstat()
    if not path.is_file() or path.is_symlink() or info.st_nlink != 1 or not 0 < info.st_size <= 2 * 1024**3:
        raise RuntimeError(f"downloaded candidate member is not a bounded regular file: {path.name}")


def _run(
    argv: list[str],
    *,
    check: bool = True,
    timeout: int = 30,
    env: dict[str, str] | None = None,
    cwd: str | Path | None = None,
):
    result = subprocess.run(
        argv,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
        cwd=cwd,
        check=False,
    )
    if check and result.returncode:
        safe = " ".join(argv[:3])
        raise RuntimeError(f"hosted fixture command failed: {safe}; exit={result.returncode}")
    return result


def _validate_inputs(app_dir: Path, updater_dir: Path, commit: str, run_id: int, attempt: int):
    app_name = APP_CANDIDATE_ARTIFACT.format(commit=commit)
    updater_name = UPDATER_CANDIDATE_ARTIFACT.format(commit=commit)
    app = app_dir / app_name
    updater = updater_dir / updater_name
    if {item.name for item in app_dir.glob("*.tar.zst")} != {app_name}:
        raise RuntimeError("offline candidate artifact directory is not exact")
    if {item.name for item in updater_dir.glob("*.tar.zst")} != {updater_name}:
        raise RuntimeError("updater runtime artifact directory is not exact")
    _require_regular(app)
    _require_regular(updater)
    app_meta = _read_json(app_dir / "candidate-evidence.json")
    updater_meta = _read_json(updater_dir / "updater-evidence.json")
    if (
        app_meta.get("kind") != "unsigned-offline-bundle-candidate"
        or updater_meta.get("kind") != "unsigned-updater-runtime-ci-candidate"
        or app_meta.get("repository") != "Beykus-Y/Jarvis-Core"
        or app_meta.get("commit") != commit
        or app_meta.get("workflow_run") != {"id": run_id, "attempt": attempt, "conclusion": "unknown"}
        or app_meta.get("artifact") != {"id": app_name, "sha256": _sha256(app)}
    ):
        raise RuntimeError("official app candidate evidence does not match this exact workflow run and digest")
    expected_bundle = {"id": app_name, "sha256": _sha256(app)}
    if (
        updater_meta.get("repository") != "Beykus-Y/Jarvis-Core"
        or updater_meta.get("commit") != commit
        or updater_meta.get("workflow_run") != {"id": run_id, "attempt": attempt, "conclusion": "unknown"}
        or updater_meta.get("artifact") != {"id": updater_name, "sha256": _sha256(updater)}
        or updater_meta.get("candidate_bundle") != expected_bundle
        or updater_meta.get("install_root") != "/opt/jarvis-core-updater/releases/{commit}"
        or updater_meta.get("owner_signature") != "not-present; owner review/signature remains required"
    ):
        raise RuntimeError("updater candidate evidence does not bind this workflow run and app bundle")
    return app, updater, app_meta, updater_meta


def _installer_release(artifact: Path, commit: str, run_id: int) -> VerifiedRelease:
    digest = _sha256(artifact)
    ci = CIRun(
        run_id,
        "Beykus-Y/Jarvis-Core",
        "CI",
        commit,
        "in_progress",
        None,
        int(os.environ.get("GITHUB_RUN_ATTEMPT", "1")),
        (),
    )
    # The digest has been checked against unsigned metadata from this workflow;
    # this object bypasses ReleaseVerifier only in the disposable CI installer
    # test. It is not owner approval and cannot authorize a host update.
    return VerifiedRelease(
        stage_id="hosted_ci_fixture",
        commit=commit,
        artifact_id=artifact.name,
        artifact_sha256=digest,
        manifest_sha256="0" * 64,
        approval_id="ci_fixture_no_owner_approval",
        approval_expires_at="2099-01-01T00:00:00Z",
        manifest={},
        approval={},
        artifact_path=artifact,
        ci_run=ci,
    )


def _assert_runner() -> None:
    if os.geteuid() != 0:
        raise RuntimeError("native systemd acceptance must run as root only on its disposable hosted VM")
    if os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
        raise RuntimeError("native systemd acceptance is limited to GitHub-hosted ephemeral runners")
    if Path("/proc/1/comm").read_text(encoding="ascii").strip() != "systemd":
        raise RuntimeError("hosted acceptance VM PID 1 is not systemd")
    if not Path("/run/systemd/system").is_dir():
        raise RuntimeError("hosted acceptance VM has no systemd manager directory")
    _run(["/usr/bin/systemctl", "is-system-running"], check=False)


def _preflight_fixed_paths(commit: str) -> None:
    for candidate in (
        APP_RELEASE_ROOT,
        APP_RELEASE_ROOT / commit,
        UPDATER_RELEASE_ROOT.parent,
        UPDATER_RELEASE_ROOT,
        UPDATER_RELEASE_ROOT / commit,
        APP_CURRENT,
        Path("/etc/jarvis-core"),
        Path("/etc/jarvis-worker"),
        APP_CONFIG,
        WORKER_CONFIG,
        FAKE_OPENCODE,
        Path("/var/lib/jarvis-worker/projects"),
        Path("/var/lib/jarvis-worker/worktrees"),
        Path("/var/lib/jarvis-core"),
        Path("/var/lib/jarvis-worker"),
        *(Path("/etc/systemd/system") / unit for unit in UNITS),
        Path("/run/systemd/system/jarvisworkers.slice"),
    ):
        if candidate.exists() or candidate.is_symlink():
            raise RuntimeError(f"disposable runner fixed-path collision: {candidate}")
    if any(_account_exists(name) for name in ("jarvis-core", "jarvis-exec")):
        raise RuntimeError("disposable runner already has a Jarvis service account")
    if any(_group_exists(name) for name in ("jarvis-core", "jarvis-worker")):
        raise RuntimeError("disposable runner already has a Jarvis service group")
    with socket.socket() as sock:
        try:
            sock.bind(("127.0.0.1", 8765))
        except OSError as exc:
            raise RuntimeError("fixed MCP test port is occupied on the disposable runner") from exc


def _account_exists(name: str) -> bool:
    try:
        pwd.getpwnam(name)
        return True
    except KeyError:
        return False


def _group_exists(name: str) -> bool:
    try:
        grp.getgrnam(name)
        return True
    except KeyError:
        return False


def _clear_tree(root: Path) -> None:
    if not root.exists() and not root.is_symlink():
        return
    if root.is_symlink() or root.is_file():
        root.unlink()
        return
    for path in sorted(root.rglob("*"), key=lambda item: len(item.parts), reverse=True):
        if path.is_symlink() or path.is_file():
            path.chmod(0o600) if not path.is_symlink() else None
            path.unlink()
        elif path.is_dir():
            path.chmod(0o700)
    root.chmod(0o700)
    shutil.rmtree(root)


def _install_release(artifact: Path, release_root: Path, commit: str, run_id: int) -> Path:
    release_root.mkdir(parents=True, mode=0o700, exist_ok=True)
    return ZstdReleaseInstaller().install(_installer_release(artifact, commit, run_id), release_root)


def _extract_updater_package(artifact: Path, destination: Path) -> Path:
    if destination.exists() or destination.is_symlink():
        raise RuntimeError("fixed updater catalog path already exists")
    destination.mkdir(mode=0o700, parents=True)
    process = subprocess.Popen(
        ["/usr/bin/zstd", "-dc", "--", str(artifact)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        close_fds=True,
    )
    seen: set[str] = set()
    total = 0
    try:
        assert process.stdout is not None
        with tarfile.open(fileobj=process.stdout, mode="r|") as archive:
            for member in archive:
                name = member.name
                if not isinstance(name, str) or "\\" in name or "\x00" in name:
                    raise RuntimeError("updater archive contains an invalid member name")
                relative = PurePosixPath(name)
                if relative.is_absolute() or any(part in {"", ".", ".."} for part in relative.parts):
                    raise RuntimeError("updater archive member escapes its package root")
                if not relative.parts or relative.parts[0] != "updater":
                    raise RuntimeError("updater archive must contain only an updater/ root")
                parts = relative.parts[1:]
                if not parts:
                    if not member.isdir():
                        raise RuntimeError("updater archive root is not a directory")
                    continue
                key = "/".join(parts)
                if key in seen:
                    raise RuntimeError("updater archive contains a duplicate member")
                seen.add(key)
                path = destination.joinpath(*parts)
                if not (member.isdir() or member.isfile()) or member.issym() or member.islnk():
                    raise RuntimeError("updater archive contains a link or special member")
                if member.isdir():
                    path.mkdir(mode=0o700, parents=True, exist_ok=True)
                    continue
                if member.size < 0 or member.size > 2 * 1024**3:
                    raise RuntimeError("updater archive member has an invalid size")
                total += member.size
                if total > 2 * 1024**3 or len(seen) > 100_000:
                    raise RuntimeError("updater archive exceeds its unpacked limits")
                path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
                source = archive.extractfile(member)
                if source is None:
                    os.close(fd)
                    raise RuntimeError("updater archive file body is unavailable")
                try:
                    remaining = member.size
                    with os.fdopen(fd, "wb") as output:
                        while remaining:
                            chunk = source.read(min(1024 * 1024, remaining))
                            if not chunk:
                                raise RuntimeError("updater archive member was truncated")
                            output.write(chunk)
                            remaining -= len(chunk)
                        output.flush()
                        os.fsync(output.fileno())
                        os.fchmod(output.fileno(), 0o555 if member.mode & 0o111 else 0o444)
                finally:
                    source.close()
        if process.wait(timeout=30) != 0:
            raise RuntimeError("zstd rejected the updater runtime artifact")
    except Exception:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        _clear_tree(destination)
        raise
    return destination


def _install_owner_runtime(runtime_root: Path, commit: str) -> None:
    metadata_path = runtime_root / "updater-runtime.json"
    metadata = _read_json(metadata_path)
    if (
        metadata.get("kind") != "independent-owner-updater-runtime"
        or metadata.get("commit") != commit
        or metadata.get("install_root") != "/opt/jarvis-core-updater/releases/{commit}"
    ):
        raise RuntimeError("installed updater runtime manifest has the wrong fixed install contract")
    hashes = metadata.get("updater_sources")
    if not isinstance(hashes, dict) or set(hashes) == set():
        raise RuntimeError("installed updater runtime manifest has no source inventory")
    expected_relative = {f"updater-source/deploy/updater/{name}" for name in UPDATER_MODULES}
    if set(hashes) != expected_relative:
        raise RuntimeError("updater package source inventory does not match the fixed module allowlist")
    runtime_lock = runtime_root / "wheelhouse/runtime-requirements.txt"
    app_lock = runtime_root / "wheelhouse/app-wheel-requirements.txt"
    if (
        not runtime_lock.is_file()
        or not app_lock.is_file()
        or _sha256(runtime_lock) != metadata.get("runtime_requirements_sha256")
        or _sha256(app_lock) != metadata.get("app_wheel_requirements_sha256")
    ):
        raise RuntimeError("updater runtime lockfile digest does not match its embedded inventory")
    target = _read_json(runtime_root / "runtime-target.json")
    if target != {
        "os": "Ubuntu 22.04",
        "architecture": "x86_64",
        "implementation": "CPython",
        "python": "3.10",
        "abi": "cp310",
        "soabi": "cpython-310-x86_64-linux-gnu",
        "system_python": "python3.10",
    }:
        raise RuntimeError("updater runtime target does not match the hosted fixture platform")
    for relative, expected in hashes.items():
        source = runtime_root / relative
        checkout_source = ROOT / "deploy/updater" / PurePosixPath(relative).name
        if (
            not source.is_file()
            or source.is_symlink()
            or _sha256(source) != expected
            or not checkout_source.is_file()
            or _sha256(checkout_source) != expected
        ):
            raise RuntimeError("installed updater runtime source hash does not match its embedded inventory")
    system_python = Path("/usr/bin/python3.10")
    if not system_python.is_file() or not os.access(system_python, os.X_OK):
        raise RuntimeError("Ubuntu 22.04 system CPython 3.10 is unavailable for the fixed updater venv")
    venv = runtime_root / ".venv"
    _run([str(system_python), "-m", "venv", "--copies", str(venv)], timeout=45)
    updater_python = venv / "bin/python"
    wheelhouse = runtime_root / "wheelhouse"
    for requirement_file in ("runtime-requirements.txt", "app-wheel-requirements.txt"):
        installed = _run(
            [
                str(updater_python),
                "-m",
                "pip",
                "install",
                "--no-index",
                "--no-compile",
                "--find-links",
                str(wheelhouse),
                "--require-hashes",
                "--no-deps",
                "-r",
                str(wheelhouse / requirement_file),
            ],
            check=False,
            timeout=120,
        )
        if installed.returncode:
            raise RuntimeError(
                f"offline updater dependency install failed for {requirement_file}; exit={installed.returncode}"
            )
    _run([str(updater_python), "-m", "pip", "check"], timeout=45, cwd="/tmp")
    package_root = venv / "lib/python3.10/site-packages/deploy/updater"
    package_root.mkdir(parents=True)
    for relative in expected_relative:
        shutil.copyfile(runtime_root / relative, package_root / PurePosixPath(relative).name)
    updater_cli = venv / "bin/jarvis-core-update"
    updater_cli.write_text(
        "#!/bin/sh\nset -eu\nexec " + str(updater_python) + ' -m deploy.updater.update_runner "$@"\n',
        encoding="utf-8",
    )
    updater_cli.chmod(0o755)
    probe = (
        "import deploy.updater.update_runner as u, jarvis_core, json, pathlib, sys; "
        "r=pathlib.Path(sys.prefix).resolve(); "
        "assert pathlib.Path(u.__file__).resolve().is_relative_to(pathlib.Path(sys.argv[1]).resolve()); "
        "assert pathlib.Path(jarvis_core.__file__).resolve().is_relative_to(r); "
        "assert pathlib.Path(u.__file__).resolve().is_relative_to(r); "
        "print(json.dumps({'prefix':str(r),'updater':u.__file__,'app_dependency':jarvis_core.__file__},sort_keys=True))"
    )
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env["PYTHONNOUSERSITE"] = "1"
    result = _run([str(updater_python), "-c", probe, str(venv)], timeout=30, env=env, cwd="/tmp")
    if str(ROOT) in result.stdout:
        raise RuntimeError("independent updater runtime imports from checkout")
    _run([str(updater_cli), "--help"], timeout=30, env=env, cwd="/tmp")
    for directory, dirs, files in os.walk(runtime_root, topdown=False):
        for name in files:
            path = Path(directory) / name
            if path.is_symlink():
                continue
            path.chmod(0o555 if path.stat().st_mode & 0o111 else 0o444)
        for name in dirs:
            path = Path(directory) / name
            if path.is_symlink():
                continue
            path.chmod(0o555)
    runtime_root.chmod(0o555)


def _mkdir(path: Path, mode: int, owner: str | None = None, group: str | None = None) -> None:
    path.mkdir(mode=mode, parents=True, exist_ok=False)
    if owner is not None or group is not None:
        shutil.chown(path, user=owner, group=group)


def _write_private(path: Path, text: str, mode: int = 0o600) -> None:
    path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(text)
        stream.flush()
        os.fsync(stream.fileno())


def _unit_contents() -> None:
    for name, source in UNIT_FILES.items():
        text = source.read_text(encoding="utf-8")
        if not validate_fixed_unit_text(name, text):
            raise RuntimeError(f"checked-in unit command does not match fixed updater contract: {name}")
        target = Path("/etc/systemd/system") / name
        _write_private(target, text, mode=0o644)
    slice_text = (
        "[Unit]\nDescription=Disposable Jarvis acceptance worker slice\n\n"
        "[Slice]\nCPUQuota=200%\nMemoryMax=2G\nTasksMax=512\n"
    )
    _write_private(Path("/run/systemd/system/jarvisworkers.slice"), slice_text, mode=0o644)
    _run(["/usr/bin/systemctl", "daemon-reload"])


def _create_accounts_and_state(app_release: Path) -> None:
    _run(["/usr/sbin/groupadd", "--system", "jarvis-worker"])
    _run(["/usr/sbin/groupadd", "--system", "jarvis-core"])
    _run(["/usr/sbin/groupadd", "--system", "jarvis-control"])
    _run(
        [
            "/usr/sbin/useradd",
            "--system",
            "--no-create-home",
            "--gid",
            "jarvis-core",
            "--groups",
            "jarvis-worker,jarvis-control",
            "--shell",
            "/usr/sbin/nologin",
            "jarvis-core",
        ]
    )
    _run(
        [
            "/usr/sbin/useradd",
            "--system",
            "--no-create-home",
            "--gid",
            "jarvis-worker",
            "--shell",
            "/usr/sbin/nologin",
            "jarvis-exec",
        ]
    )
    control_uid = pwd.getpwnam("jarvis-core").pw_uid
    worker_uid = pwd.getpwnam("jarvis-exec").pw_uid
    if control_uid == worker_uid:
        raise RuntimeError("disposable fixture did not create distinct control and worker UIDs")
    worker_gid = grp.getgrnam("jarvis-worker").gr_gid
    if worker_gid not in os.getgrouplist("jarvis-core", pwd.getpwnam("jarvis-core").pw_gid):
        raise RuntimeError("disposable control account is missing the shared worker group")
    for path in (
        Path("/var/lib/jarvis-core"),
        Path("/var/lib/jarvis-core/home"),
        Path("/var/lib/jarvis-worker"),
        Path("/var/lib/jarvis-worker/home"),
        Path("/var/lib/jarvis-worker/tasks"),
        Path("/etc/jarvis-core"),
        Path("/etc/jarvis-worker"),
    ):
        path.mkdir(parents=True, mode=0o700, exist_ok=False)
    shutil.chown(Path("/var/lib/jarvis-core"), user="jarvis-core", group="jarvis-core")
    shutil.chown(Path("/var/lib/jarvis-core/home"), user="jarvis-core", group="jarvis-core")
    shutil.chown(Path("/var/lib/jarvis-worker"), user="jarvis-exec", group="jarvis-worker")
    shutil.chown(Path("/var/lib/jarvis-worker/home"), user="jarvis-exec", group="jarvis-worker")
    shutil.chown(Path("/var/lib/jarvis-worker/tasks"), user="jarvis-exec", group="jarvis-worker")
    # The supervisor writes reservations into tasks as jarvis-core; the
    # executor owns the spool and both services use the fixed shared group.
    # Model the installed setgid directories, not the private HOME mode.
    for directory in (Path("/var/lib/jarvis-worker"), Path("/var/lib/jarvis-worker/tasks")):
        directory.chmod(0o2770)
    for path in (
        Path("/var/lib/jarvis-worker/projects"),
        Path("/var/lib/jarvis-worker/worktrees"),
    ):
        path.mkdir(mode=0o2770, parents=True, exist_ok=False)
        shutil.chown(path, user="jarvis-core", group="jarvis-worker")
        path.chmod(0o2770)
    project = Path("/var/lib/jarvis-worker/projects/mcp-smoke")
    project.mkdir(mode=0o2770)
    shutil.chown(project, user="jarvis-core", group="jarvis-worker")
    _run(["/usr/bin/git", "init", "--quiet", str(project)])
    _run(["/usr/bin/git", "-C", str(project), "config", "user.email", "acceptance@invalid.local"])
    _run(["/usr/bin/git", "-C", str(project), "config", "user.name", "Disposable Acceptance"])
    (project / "README.md").write_text("Disposable systemd MCP task fixture.\n", encoding="utf-8")
    _run(["/usr/bin/git", "-C", str(project), "add", "README.md"])
    _run(["/usr/bin/git", "-C", str(project), "commit", "--quiet", "-m", "fixture"])
    for path in sorted(project.rglob("*"), key=lambda item: len(item.parts), reverse=True):
        shutil.chown(path, user="jarvis-core", group="jarvis-worker")
        path.chmod(0o2770 if path.is_dir() else 0o660)
    project.chmod(0o2770)
    _write_private(
        FAKE_OPENCODE,
        """#!/usr/bin/python3
import json, sys
args = sys.argv[1:]
if args == ["--version"]:
    print("opencode acceptance-fixture")
elif args == ["models"]:
    print("opencode/deepseek-v4.1-flash-free")
elif len(args) >= 3 and args[:2] == ["session", "export"]:
    print(json.dumps({"info":{"id":args[2],"model":{"providerID":"opencode","id":"deepseek-v4.1-flash-free"},"outcome":"success"},"messages":[]}))
elif args and args[0] == "run":
    print(json.dumps({"type":"step_start","sessionID":"fixture-session","part":{"type":"step-start"}}), flush=True)
    print(json.dumps({"type":"text","sessionID":"fixture-session","part":{"type":"text","text":"DISPOSABLE MCP TASK COMPLETED"}}), flush=True)
    print(json.dumps({"type":"step_finish","sessionID":"fixture-session","part":{"type":"step-finish","reason":"stop","cost":0,"tokens":{"input":1,"output":1}}}), flush=True)
else:
    print("unsupported acceptance fixture command", file=sys.stderr)
    raise SystemExit(2)
""",
        mode=0o755,
    )
    shutil.chown(FAKE_OPENCODE, user="root", group="root")
    shutil.chown(app_release.parent, user="root", group="jarvis-core")
    # Test-only OAuth material stays in this disposable VM and is never printed.
    password_hash = _run(
        [
            str(APP_CURRENT / ".venv/bin/python"),
            "-c",
            "from jarvis_core.auth import hash_password; print(hash_password('" + TEST_PASSWORD + "'))",
        ],
        timeout=30,
    ).stdout.strip()
    if not password_hash.startswith("scrypt$"):
        raise RuntimeError("installed app did not create the temporary OAuth password hash")
    _write_private(
        APP_CONFIG,
        "\n".join(
            (
                "JARVIS_AUTH_MODE=oauth",
                "JARVIS_DATA_DIR=/var/lib/jarvis-core",
                "JARVIS_DB_PATH=/var/lib/jarvis-core/jarvis.db",
                "JARVIS_OAUTH_PASSWORD_HASH=" + password_hash,
                "JARVIS_WORKER_ROOT=/var/lib/jarvis-worker",
                "JARVIS_PROJECTS_ROOT=/var/lib/jarvis-worker/projects",
                "JARVIS_WORKTREES_ROOT=/var/lib/jarvis-worker/worktrees",
                "JARVIS_EXECUTOR_USER=jarvis-exec",
                "JARVIS_EXECUTOR_GROUP=jarvis-worker",
                "JARVIS_AGENT_MAX_CONCURRENCY=2",
                "JARVIS_SUPERVISOR_POLL_SECONDS=0.05",
                f"JARVIS_OPENCODE_BIN={FAKE_OPENCODE}",
                "JARVIS_LOG_LEVEL=WARNING",
                "",
            )
        ),
    )
    _write_private(
        WORKER_CONFIG,
        "\n".join(
            (
                "JARVIS_WORKER_ROOT=/var/lib/jarvis-worker",
                f"JARVIS_OPENCODE_BIN={FAKE_OPENCODE}",
                "JARVIS_WORKER_POLL_SECONDS=0.05",
                "JARVIS_AGENT_MAX_CONCURRENCY=2",
                "JARVIS_LOG_LEVEL=WARNING",
                "",
            )
        ),
    )
    shutil.chown(APP_CONFIG, user="jarvis-core", group="jarvis-core")
    shutil.chown(WORKER_CONFIG, user="jarvis-exec", group="jarvis-worker")


def _systemctl(*args: str, check: bool = True, timeout: int = 40):
    return _run(["/usr/bin/systemctl", *args], check=check, timeout=timeout)


def _stop_units() -> None:
    _systemctl("stop", *UNITS, check=False, timeout=45)
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        states = [_systemctl("is-active", unit, check=False).stdout.strip() for unit in UNITS]
        if all(state in {"inactive", "failed", "unknown"} for state in states):
            return
        time.sleep(0.1)
    raise RuntimeError("one or more disposable Jarvis units did not stop")


def _start_units() -> None:
    _systemctl("start", *UNITS, timeout=60)
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if all(_systemctl("is-active", unit, check=False).stdout.strip() == "active" for unit in UNITS):
            return
        time.sleep(0.1)
    raise RuntimeError("one or more installed-release Jarvis services did not become active")


def _probe_mcp(app_release: Path) -> None:
    probe_fd, probe_name = tempfile.mkstemp(prefix="jarvis-installed-mcp-probe-", suffix=".py")
    os.close(probe_fd)
    probe = Path(probe_name)
    probe.write_text(
        """import asyncio, base64, hashlib, json, os, secrets, sqlite3, sys, time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
import httpx2

base = 'http://127.0.0.1:8765'
resource = base + '/mcp'
password = os.environ['JARVIS_ACCEPTANCE_TEST_PASSWORD']

async def main():
    async with httpx2.AsyncClient(timeout=15, follow_redirects=False) as http:
        deadline = asyncio.get_running_loop().time() + 15
        while True:
            try:
                metadata = await http.get(base + '/.well-known/oauth-authorization-server')
                break
            except httpx2.ConnectError:
                if asyncio.get_running_loop().time() >= deadline:
                    raise
                await asyncio.sleep(0.1)
        assert metadata.status_code == 200, f'oauth metadata HTTP {metadata.status_code}'
        redirect_uri = 'http://127.0.0.1:49152/acceptance'
        async def authorize(scope, suffix):
            registration = await http.post(base + '/register', json={
                'client_name':'disposable installed-release acceptance ' + suffix,
                'redirect_uris':[redirect_uri], 'token_endpoint_auth_method':'none',
                'grant_types':['authorization_code','refresh_token'],
                'response_types':['code'], 'scope':scope})
            assert registration.status_code == 201, f'register HTTP {registration.status_code} for {suffix}'
            client = registration.json()['client_id']
            verifier = secrets.token_urlsafe(48)
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
            auth = await http.get(base + '/authorize', params={
                'response_type':'code','client_id':client,'redirect_uri':redirect_uri,
                'code_challenge':challenge,'code_challenge_method':'S256','state':'fixture',
                'scope':scope,'resource':resource})
            assert auth.status_code == 302, f'authorize HTTP {auth.status_code} for {suffix}'
            login_page = await http.get(auth.headers['location'])
            assert login_page.status_code == 200, f'login page HTTP {login_page.status_code} for {suffix}'
            request_id = parse_qs(urlsplit(auth.headers['location']).query)['request_id'][0]
            login = await http.post(base + '/oauth/login', data={'request_id':request_id,'password':password})
            assert login.status_code == 303, f'login HTTP {login.status_code} for {suffix}'
            code = parse_qs(urlsplit(login.headers['location']).query)['code'][0]
            token_response = await http.post(base + '/token', data={
                'grant_type':'authorization_code','code':code,'redirect_uri':redirect_uri,
                'client_id':client,'code_verifier':verifier})
            assert token_response.status_code == 200, f'token HTTP {token_response.status_code} for {suffix}'
            return token_response.json()['access_token']

        token = await authorize('jarvis.read jarvis.write','task')
        async def call_tool(name, arguments, call_id):
            response = await http.post(resource, headers={
                'Accept':'application/json, text/event-stream','Content-Type':'application/json',
                'Mcp-Protocol-Version':'2026-07-28','Mcp-Method':'tools/call','Mcp-Name':name,
                'Authorization':'Bearer ' + token}, json={
                'jsonrpc':'2.0','id':call_id,'method':'tools/call','params':{
                    'name':name,'arguments':arguments,'_meta':{
                        'io.modelcontextprotocol/protocolVersion':'2026-07-28',
                        'io.modelcontextprotocol/clientCapabilities':{}}}})
            assert response.status_code == 200, f'authenticated {name} HTTP {response.status_code}'
            if response.headers.get('content-type','').startswith('text/event-stream'):
                payload = next(json.loads(line[5:].strip()) for line in response.text.splitlines() if line.startswith('data:'))
            else:
                payload = response.json()
            result = payload.get('result',{})
            assert not result.get('isError'), f'authenticated {name} returned a tool error'
            return result.get('structuredContent',{})

        assert (await call_tool('ping',{},1)).get('status') == 'ok', 'authenticated ping did not report ok'
        task = await call_tool('start_agent_task',{
            'project':'mcp-smoke','model':'opencode/deepseek-v4.1-flash-free',
            'prompt':'Complete the disposable no-network acceptance task.','timeout_seconds':10},2)
        task_id = task.get('task_id')
        assert isinstance(task_id,str) and task.get('status') == 'queued', 'authenticated task was not queued'
        deadline = asyncio.get_running_loop().time() + 20
        while True:
            status = await call_tool('get_agent_task_status',{'task_id':task_id},3)
            if status.get('status') in {'completed','failed','cancelled','timed_out','interrupted'}:
                break
            if asyncio.get_running_loop().time() >= deadline:
                worker_limits = await call_tool('get_agent_limits',{},30)
                task_root = Path('/var/lib/jarvis-worker/tasks') / task_id
                def record_state(name, fields):
                    path = task_root / name
                    if not path.exists():
                        return {'present':False}
                    try:
                        value = json.loads(path.read_text())
                        return {'present':True,'uid':path.stat().st_uid,**{key:value.get(key) for key in fields}}
                    except Exception as exc:
                        return {'present':True,'uid':path.stat().st_uid,'read_error':type(exc).__name__}
                diagnostic = json.dumps({
                    'acceptance_diagnostic':'task_timeout',
                    'task_status':{key:status.get(key) for key in ('status','attempts','started_at','stop_reason','result_available')},
                    'worker_runtime':{key:worker_limits.get('worker_runtime',{}).get(key) for key in ('status','max_concurrency')},
                    'task_directory':task_root.is_dir(),
                    'reservation_request':record_state('reservation-request.json',('state','reservation_bytes')),
                    'reservation_ack':record_state('reservation-ack.json',('state','reason','memory_current_bytes','memory_max_bytes')),
                    'claimed':(task_root / 'claimed').exists(),
                    'started':(task_root / 'started.json').exists(),
                    'worker_status':record_state('status.json',('state','stop_reason')),
                },sort_keys=True,separators=(',',':'))
                print(diagnostic, file=sys.stderr, flush=True)
                raise AssertionError('MCP task did not reach a terminal state within 20 seconds')
            await asyncio.sleep(0.1)
        assert status.get('status') == 'completed' and status.get('started_at') and status.get('attempts',0) >= 1, (
            'MCP task did not complete after a real worker start: ' + repr((status.get('status'), status.get('stop_reason')))
        )
        assert status.get('result_available') is True, 'completed task did not publish a result'
        with sqlite3.connect('/var/lib/jarvis-core/jarvis.db') as db:
            rows = db.execute(
                "SELECT name FROM event_occurrences WHERE data_json LIKE ? AND name IN ('task.started','task.completed')",
                ('%' + task_id + '%',),
            ).fetchall()
        assert {row[0] for row in rows} == {'task.started','task.completed'}, 'native task events were not both recorded'
        print('installed-runtime-mcp-task=completed task.started=recorded task.completed=recorded')
        token = await authorize('jarvis.read jarvis.maintenance','maintenance')
        fence = await call_tool('begin_maintenance',{'timeout_seconds':5},4)
        assert fence.get('mode') == 'health_only', 'fixture did not enter health-only maintenance'
        stopped = await asyncio.create_subprocess_exec('/usr/bin/systemctl','stop','jarvis-core-worker.service')
        assert await stopped.wait() == 0, 'fixture could not stop worker unit'
        assert not os.path.exists('/var/lib/jarvis-worker/worker-identity.json'), 'worker identity remained after unit stop'

        async def restart_worker_after_delay():
            await asyncio.sleep(2)
            process = await asyncio.create_subprocess_exec('/usr/bin/systemctl','start','jarvis-core-worker.service')
            return await process.wait()

        restart = asyncio.create_task(restart_worker_after_delay())
        started = time.monotonic()
        limits = await call_tool('get_agent_limits',{},5)
        elapsed = time.monotonic() - started
        assert await restart == 0, 'fixture could not restart worker unit'
        worker = limits.get('worker_runtime',{})
        assert limits.get('resource_limits',{}).get('max_concurrency') == 2, 'control slot count did not match fixture'
        assert worker.get('status') == 'ready' and worker.get('max_concurrency') == 2, (
            'one authenticated limits call did not confirm the restarted two-slot worker: '
            + repr((worker.get('status'), worker.get('max_concurrency'), os.path.exists('/var/lib/jarvis-worker/worker-identity.json')))
        )
        assert 1.5 <= elapsed < 15, f'limits call did not wait within the bounded client budget: {elapsed:.2f}s'
        resumed = await call_tool('resume_maintenance',{'generation':fence['generation']},6)
        assert resumed.get('mode') == 'normal', 'fixture could not resume after health-only probe'
        print('installed-release-oauth-metadata=passed authenticated-mcp-ping=passed worker-stop-start=passed single-limits-call-worker-ready=passed slots=2')

asyncio.run(main())
""",
        encoding="utf-8",
    )
    probe.chmod(0o600)
    env = os.environ.copy()
    env["JARVIS_ACCEPTANCE_TEST_PASSWORD"] = TEST_PASSWORD
    try:
        result = _run(
            [str(app_release / ".venv/bin/python"), str(probe)],
            check=False,
            timeout=45,
            env=env,
        )
        if result.returncode == 0:
            marker = "installed-runtime-mcp-task=completed task.started=recorded task.completed=recorded"
            if marker not in result.stdout:
                raise RuntimeError("installed-release MCP probe omitted its successful task evidence marker")
            print(marker)
        if result.returncode:
            fixture_evidence = next(
                (
                    line.strip()[:1200]
                    for line in result.stderr.splitlines()
                    if line.strip().startswith('{"acceptance_diagnostic":"task_timeout"')
                ),
                None,
            )
            allowed_prefixes = (
                "AssertionError:",
                "ModuleNotFoundError:",
                "ImportError:",
                "TimeoutError:",
                "ConnectionError:",
            )
            safe_line = next(
                (line.strip() for line in result.stderr.splitlines() if line.strip().startswith(allowed_prefixes)),
                None,
            )
            if safe_line is not None:
                diagnostic = safe_line[:160]
            else:
                exception_type = next(
                    (
                        match.group(1)
                        for line in reversed(result.stderr.splitlines())
                        if (match := re.match(r"^([A-Za-z_][A-Za-z0-9_.]*)(?::|$)", line.strip()))
                    ),
                    None,
                )
                diagnostic = (
                    f"exception-class={exception_type}"
                    if exception_type
                    else "probe-child-failed-without-allowlisted-diagnostic"
                )
            raise RuntimeError(
                f"installed-release OAuth/MCP probe failed; exit={result.returncode}; diagnostic={diagnostic}"
                + (f"; fixture_evidence={fixture_evidence}" if fixture_evidence else "")
            )
    finally:
        probe.unlink(missing_ok=True)


def _assert_installed_services(app_release: Path) -> None:
    resolved_current = APP_CURRENT.resolve(strict=True)
    expected_release = app_release.resolve(strict=True)
    if resolved_current != expected_release:
        raise RuntimeError("fixed current link does not resolve to the installed CI release")
    for unit in EXPECTED_UNIT_COMMANDS:
        active = _systemctl("is-active", unit, check=False).stdout.strip()
        props = _systemctl("show", unit, "--property=ExecStart", "--value").stdout.strip()
        if active != "active" or "/opt/jarvis-core-current/.venv/bin/jarvis-core" not in props:
            raise RuntimeError(f"fixed installed-release service is not active or has a wrong ExecStart: {unit}")
        deadline = time.monotonic() + 5.0
        actual_cwd: Path | None = None
        while time.monotonic() < deadline:
            pid_result = _systemctl("show", unit, "--property=MainPID", "--value")
            pid = int(pid_result.stdout.strip())
            if pid > 1:
                try:
                    actual_cwd = Path(f"/proc/{pid}/cwd").resolve(strict=True)
                    if actual_cwd == expected_release:
                        break
                except OSError:
                    pass
            time.sleep(0.1)
        if actual_cwd != expected_release:
            raise RuntimeError(
                f"service main process cwd is outside the installed release: {unit} (got {actual_cwd}, expected {expected_release})"
            )


def _seed_and_backup_database(work: Path) -> Path:
    _stop_units()
    database = Path("/var/lib/jarvis-core/jarvis.db")
    backup = work / "sqlite-backup.db"
    with sqlite3.connect(database) as live, sqlite3.connect(backup) as saved:
        live.execute(
            "CREATE TABLE IF NOT EXISTS updater_acceptance_fixture (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        live.execute("INSERT OR REPLACE INTO updater_acceptance_fixture VALUES ('release', 'official-candidate')")
        live.commit()
        live.backup(saved)
    return backup


def _forced_rollback(app_release: Path, work: Path) -> None:
    backup = _seed_and_backup_database(work)
    bad_release = APP_RELEASE_ROOT / ("fixture-bad-" + app_release.name)
    shutil.copytree(app_release, bad_release, symlinks=False)
    launcher = bad_release / ".venv/bin/jarvis-core"
    launcher.chmod(0o755)
    launcher.write_text("#!/bin/sh\nexit 41\n", encoding="utf-8")
    target = APP_RELEASE_ROOT.relative_to(APP_CURRENT.parent)
    relative_bad = Path("jarvis-core-releases") / bad_release.name
    temporary_link = APP_CURRENT.with_name(".jarvis-core-current-bad")
    temporary_link.symlink_to(relative_bad)
    os.replace(temporary_link, APP_CURRENT)
    _systemctl("start", *UNITS, check=False, timeout=60)
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        states = [_systemctl("is-active", unit, check=False).stdout.strip() for unit in UNITS]
        if all(state != "active" for state in states):
            break
        time.sleep(0.2)
    if all(_systemctl("is-active", unit, check=False).stdout.strip() == "active" for unit in UNITS):
        raise RuntimeError("forced bad release unexpectedly remained healthy under systemd")
    _stop_units()
    restore_link = APP_CURRENT.with_name(".jarvis-core-current-restore")
    restore_link.symlink_to(target / app_release.name)
    os.replace(restore_link, APP_CURRENT)
    database = Path("/var/lib/jarvis-core/jarvis.db")
    with sqlite3.connect(database) as live, sqlite3.connect(backup) as saved:
        saved.backup(live)
    with sqlite3.connect(database) as live:
        row = live.execute("SELECT value FROM updater_acceptance_fixture WHERE key='release'").fetchone()
    if row != ("official-candidate",):
        raise RuntimeError("forced rollback did not restore the SQLite snapshot")
    _start_units()
    if APP_CURRENT.resolve(strict=True) != app_release.resolve(strict=True):
        raise RuntimeError("forced rollback did not restore the prior release link")


def _cleanup(commit: str) -> None:
    _stop_units()
    for unit in UNITS:
        (Path("/etc/systemd/system") / unit).unlink(missing_ok=True)
    Path("/run/systemd/system/jarvisworkers.slice").unlink(missing_ok=True)
    _systemctl("daemon-reload", check=False)
    if APP_CURRENT.is_symlink():
        APP_CURRENT.unlink()
    for path in (
        APP_RELEASE_ROOT / commit,
        APP_RELEASE_ROOT / ("fixture-bad-" + commit),
        UPDATER_RELEASE_ROOT / commit,
    ):
        _clear_tree(path)
    for root in (APP_RELEASE_ROOT, UPDATER_RELEASE_ROOT):
        if root.exists() and not any(root.iterdir()):
            root.rmdir()
    for path in (
        APP_CONFIG,
        WORKER_CONFIG,
        FAKE_OPENCODE,
        Path("/var/lib/jarvis-core"),
        Path("/var/lib/jarvis-worker"),
        Path("/etc/jarvis-core"),
        Path("/etc/jarvis-worker"),
    ):
        _clear_tree(path)
    for user in ("jarvis-exec", "jarvis-core"):
        if _account_exists(user):
            _run(["/usr/sbin/userdel", user], check=False)
    for group in ("jarvis-worker", "jarvis-core"):
        if _group_exists(group):
            _run(["/usr/sbin/groupdel", group], check=False)


def accept(app_dir: Path, updater_dir: Path, commit: str, run_id: int, attempt: int) -> None:
    _assert_runner()
    app_artifact, updater_artifact, _app_meta, _updater_meta = _validate_inputs(
        app_dir, updater_dir, commit, run_id, attempt
    )
    _preflight_fixed_paths(commit)
    APP_RELEASE_ROOT.mkdir(parents=True, mode=0o755, exist_ok=True)
    UPDATER_RELEASE_ROOT.mkdir(parents=True, mode=0o755, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="jarvis-installed-systemd-", dir="/tmp"))
    try:
        app_release = _install_release(app_artifact, APP_RELEASE_ROOT, commit, run_id)
        updater_release = _extract_updater_package(updater_artifact, UPDATER_RELEASE_ROOT / commit)
        _install_owner_runtime(updater_release, commit)
        APP_CURRENT.symlink_to(Path("jarvis-core-releases") / commit)
        _create_accounts_and_state(app_release)
        _unit_contents()
        _start_units()
        _assert_installed_services(app_release)
        _probe_mcp(app_release)
        _forced_rollback(app_release, work)
        _assert_installed_services(app_release)
        _probe_mcp(app_release)
        print(
            json.dumps(
                {
                    "result": "passed",
                    "commit": commit,
                    "app_bundle_sha256": _sha256(app_artifact),
                    "updater_runtime_sha256": _sha256(updater_artifact),
                    "updater_install_root": str(updater_release),
                    "app_release_root": str(app_release),
                    "systemd_services": "all three ExecStart commands and main process cwd resolved to installed official release",
                    "mcp": "OAuth metadata, authenticated ping, task.started/task.completed through a non-root two-UID installed worker, and post-rollback task all passed",
                    "forced_rollback": "failed release symlink and SQLite online backup restored on disposable VM",
                    "github_run_metadata": "unsigned same-run candidate evidence; run still in progress",
                    "owner_signature": "ephemeral CI fixture only; not a signed release/approval",
                },
                sort_keys=True,
            )
        )
    finally:
        _cleanup(commit)
        shutil.rmtree(work, ignore_errors=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--app-artifact-dir", type=Path, required=True)
    parser.add_argument("--updater-artifact-dir", type=Path, required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--run-id", type=int, required=True)
    parser.add_argument("--attempt", type=int, required=True)
    args = parser.parse_args()
    accept(args.app_artifact_dir, args.updater_artifact_dir, args.commit, args.run_id, args.attempt)


if __name__ == "__main__":
    main()
