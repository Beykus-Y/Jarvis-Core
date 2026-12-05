"""Build an offline source-and-wheelhouse package for the independent updater."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import shutil
import stat
import tarfile
import tempfile
from pathlib import Path

from build_offline_bundle import _compress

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
MAX_PACKAGE_BYTES = 2 * 1024**3


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _archive_bytes(root: Path, epoch: int) -> bytes:
    if root.is_symlink() or not root.is_dir():
        raise ValueError("updater runtime package root must be a real directory")
    required = (
        "updater-runtime.json",
        "runtime-target.json",
        "wheelhouse/runtime-requirements.txt",
        "wheelhouse/app-wheel-requirements.txt",
        *(f"updater-source/deploy/updater/{name}" for name in UPDATER_MODULES),
    )
    for relative in required:
        path = root / relative
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"updater package is missing a regular required file: {relative}")
    if not list((root / "wheelhouse").glob("*.whl")):
        raise ValueError("updater package contains no pinned wheels")
    paths = sorted(root.rglob("*"), key=lambda item: item.relative_to(root).as_posix())
    if len(paths) + 1 > 100_000:
        raise ValueError("updater package exceeds its member count limit")
    output = io.BytesIO()
    total_bytes = 0
    with tarfile.open(fileobj=output, mode="w", format=tarfile.USTAR_FORMAT) as archive:
        root_info = tarfile.TarInfo("updater")
        root_info.type = tarfile.DIRTYPE
        root_info.mode = 0o755
        root_info.uid = root_info.gid = 0
        root_info.uname = root_info.gname = "root"
        root_info.mtime = epoch
        archive.addfile(root_info)
        for path in paths:
            if path.is_symlink():
                raise ValueError(f"updater package contains a link: {path.relative_to(root)}")
            relative = path.relative_to(root).as_posix()
            info = path.lstat()
            member = tarfile.TarInfo(f"updater/{relative}")
            member.uid = member.gid = 0
            member.uname = member.gname = "root"
            member.mtime = epoch
            if stat.S_ISDIR(info.st_mode):
                member.type = tarfile.DIRTYPE
                member.mode = 0o755
                archive.addfile(member)
            elif stat.S_ISREG(info.st_mode):
                total_bytes += info.st_size
                if total_bytes > MAX_PACKAGE_BYTES:
                    raise ValueError("updater package exceeds its uncompressed size limit")
                member.type = tarfile.REGTYPE
                member.size = info.st_size
                member.mode = 0o755 if info.st_mode & 0o111 else 0o644
                with path.open("rb") as stream:
                    archive.addfile(member, stream)
            else:
                raise ValueError(f"updater package contains a special file: {relative}")
    compressed = _compress(output.getvalue())
    if len(compressed) > MAX_PACKAGE_BYTES:
        raise ValueError("updater package exceeds its compressed size limit")
    return compressed


def build(
    *,
    release_root: Path,
    source_root: Path,
    commit: str,
    epoch: int,
    output: Path,
    candidate_bundle: Path,
    run_id: int,
    run_attempt: int,
) -> dict[str, object]:
    if len(commit) != 40 or any(character not in "0123456789abcdef" for character in commit):
        raise ValueError("updater runtime source pin must be an exact lowercase SHA-40")
    if run_id < 1 or run_attempt < 1:
        raise ValueError("updater runtime evidence requires a positive workflow run and attempt")
    if not candidate_bundle.is_file() or candidate_bundle.is_symlink():
        raise ValueError("exact workflow app bundle is missing or unsafe")
    identity_path = release_root / ".venv/share/jarvis-core/installed-identity.json"
    identity = json.loads(identity_path.read_text(encoding="utf-8"))
    if (
        identity.get("kind") != "installed-core"
        or identity.get("repository") != "Beykus-Y/Jarvis-Core"
        or identity.get("commit") != commit
        or not isinstance(identity.get("version"), str)
    ):
        raise ValueError("app bundle installed identity does not match the updater source pin")
    updater_source = source_root / "deploy/updater"
    files = {name: updater_source / name for name in UPDATER_MODULES}
    if any(not path.is_file() or path.is_symlink() for path in files.values()):
        raise ValueError("updater runtime source set is incomplete or contains a link")

    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="jarvis-updater-runtime-") as temp:
        root = Path(temp) / "updater"
        root.mkdir()
        shutil.copytree(release_root / "wheelhouse", root / "wheelhouse")
        shutil.copy2(release_root / "runtime-target.json", root / "runtime-target.json")
        source_dir = root / "updater-source/deploy/updater"
        source_dir.mkdir(parents=True)
        for name, path in files.items():
            shutil.copyfile(path, source_dir / name)
        runtime = {
            "schema_version": 1,
            "kind": "independent-owner-updater-runtime",
            "repository": "Beykus-Y/Jarvis-Core",
            "commit": commit,
            "version": identity["version"],
            "python": "CPython 3.10 / Ubuntu 22.04 x86_64",
            "runtime_requirements_sha256": _sha256(root / "wheelhouse/runtime-requirements.txt"),
            "app_wheel_requirements_sha256": _sha256(root / "wheelhouse/app-wheel-requirements.txt"),
            "updater_sources": {f"updater-source/deploy/updater/{name}": _sha256(path) for name, path in files.items()},
            "install_root": "/opt/jarvis-core-updater/releases/{commit}",
            "immutable_after_install": True,
        }
        (root / "updater-runtime.json").write_bytes(
            json.dumps(runtime, sort_keys=True, separators=(",", ":")).encode("utf-8")
        )
        archive = _archive_bytes(root, epoch)
        with output.open("xb") as stream:
            stream.write(archive)
            stream.flush()
            os.fsync(stream.fileno())

    return {
        "schema_version": 1,
        "kind": "unsigned-updater-runtime-ci-candidate",
        "repository": "Beykus-Y/Jarvis-Core",
        "commit": commit,
        "artifact": {"id": output.name, "sha256": _sha256(output)},
        "workflow_run": {"id": run_id, "attempt": run_attempt, "conclusion": "unknown"},
        "candidate_bundle": {"id": candidate_bundle.name, "sha256": _sha256(candidate_bundle)},
        "install_root": "/opt/jarvis-core-updater/releases/{commit}",
        "verification": "source hashes and locked offline wheelhouse embedded in updater-runtime package",
        "owner_signature": "not-present; owner review/signature remains required",
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--release-root", type=Path, required=True)
    parser.add_argument("--source-root", type=Path, required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--epoch", type=int, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--candidate-bundle", type=Path, required=True)
    parser.add_argument("--run-id", type=int, required=True)
    parser.add_argument("--run-attempt", type=int, required=True)
    parser.add_argument("--evidence", type=Path, required=True)
    args = parser.parse_args()
    evidence = build(
        release_root=args.release_root,
        source_root=args.source_root,
        commit=args.commit,
        epoch=args.epoch,
        output=args.output,
        candidate_bundle=args.candidate_bundle,
        run_id=args.run_id,
        run_attempt=args.run_attempt,
    )
    args.evidence.write_bytes(json.dumps(evidence, sort_keys=True, separators=(",", ":")).encode())


if __name__ == "__main__":
    main()
