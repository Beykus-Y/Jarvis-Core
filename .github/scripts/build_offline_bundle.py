"""Build deterministic release/ tar.zst bytes for the offline bundle fixture target."""

from __future__ import annotations

import argparse
import io
import os
import stat
import tarfile
from pathlib import Path

import zstandard

MAX_UNPACKED_BYTES = 4 * 1024**3
MAX_COMPRESSED_BYTES = 2 * 1024**3
MAX_BUNDLE_MEMBERS = 100_000


def _validate_layout(root: Path) -> None:
    required = (
        ".venv/bin/python",
        ".venv/bin/jarvis-core",
        "src/jarvis_core/__init__.py",
        ".venv/pyvenv.cfg",
        "runtime-target.json",
        ".venv/share/jarvis-core/installed-identity.json",
        "wheelhouse/runtime-requirements.txt",
        "wheelhouse/app-wheel-requirements.txt",
    )
    for relative in required:
        path = root / relative
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"bundle is missing a regular required file: {relative}")
    for relative in (".venv/bin/python", ".venv/bin/jarvis-core"):
        if not os.access(root / relative, os.X_OK):
            raise ValueError(f"bundle required executable is not executable: {relative}")
    if not list((root / "wheelhouse").glob("*.whl")):
        raise ValueError("bundle runtime wheelhouse contains no wheels")


def _archive_bytes(root: Path, epoch: int) -> bytes:
    if not root.is_dir() or root.is_symlink():
        raise ValueError("bundle root must be a real directory")
    _validate_layout(root)
    paths = sorted(root.rglob("*"), key=lambda entry: entry.relative_to(root).as_posix())
    if len(paths) + 1 > MAX_BUNDLE_MEMBERS:
        raise ValueError("bundle exceeds updater's member count limit")
    output = io.BytesIO()
    total_bytes = 0
    with tarfile.open(fileobj=output, mode="w", format=tarfile.USTAR_FORMAT) as archive:
        root_info = tarfile.TarInfo("release")
        root_info.type = tarfile.DIRTYPE
        root_info.mode = 0o755
        root_info.uid = 0
        root_info.gid = 0
        root_info.uname = "root"
        root_info.gname = "root"
        root_info.mtime = epoch
        archive.addfile(root_info)
        for path in paths:
            if path.is_symlink():
                raise ValueError(f"bundle contains symlink: {path.relative_to(root)}")
            relative = path.relative_to(root).as_posix()
            info = path.lstat()
            tar_info = tarfile.TarInfo(f"release/{relative}")
            tar_info.uid = 0
            tar_info.gid = 0
            tar_info.uname = "root"
            tar_info.gname = "root"
            tar_info.mtime = epoch
            if stat.S_ISDIR(info.st_mode):
                tar_info.type = tarfile.DIRTYPE
                tar_info.mode = 0o755
                archive.addfile(tar_info)
            elif stat.S_ISREG(info.st_mode):
                total_bytes += info.st_size
                if total_bytes > MAX_UNPACKED_BYTES:
                    raise ValueError("bundle exceeds updater's unpacked size limit")
                tar_info.type = tarfile.REGTYPE
                tar_info.size = info.st_size
                tar_info.mode = 0o755 if info.st_mode & 0o111 else 0o644
                with path.open("rb") as source:
                    archive.addfile(tar_info, source)
            else:
                raise ValueError(f"bundle contains a special file: {relative}")
    return output.getvalue()


def _compress(payload: bytes) -> bytes:
    compressor = zstandard.ZstdCompressor(
        level=19,
        threads=0,
        write_checksum=True,
        write_content_size=True,
        write_dict_id=False,
    )
    return compressor.compress(payload)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("release_root", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--epoch", type=int, required=True)
    parser.add_argument("--check-reproducible", action="store_true")
    args = parser.parse_args()
    tar_bytes = _archive_bytes(args.release_root, args.epoch)
    compressed = _compress(tar_bytes)
    if args.check_reproducible and compressed != _compress(_archive_bytes(args.release_root, args.epoch)):
        raise SystemExit("tar.zst output is not byte-reproducible")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("xb") as output:
        output.write(compressed)
        output.flush()
        os.fsync(output.fileno())
    if len(compressed) > MAX_COMPRESSED_BYTES:
        args.output.unlink()
        raise SystemExit("compressed release bundle exceeds updater's artifact size limit")
    print(f"wrote {args.output} ({len(compressed)} bytes)")


if __name__ == "__main__":
    main()
