"""Small, read-only worktree evidence independent of the model's claims."""

from __future__ import annotations

import os
import re
import selectors
import signal
import subprocess
import tempfile
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .util import secure_read_bytes

_SHA = re.compile(rb"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_GIT_TIMEOUT = 2.0


@dataclass(frozen=True)
class WorktreeSnapshot:
    identity: tuple[object, ...]
    tree: bytes
    dirty: bool
    commit: bytes
    tracked_dirty: bool


def _git(workdir: Path, view: Path, args: list[str], *, capped_bytes: int, deadline: float) -> bytes | None:
    try:
        process = subprocess.Popen(
            [
                "/usr/bin/git",
                "--no-optional-locks",
                "-c",
                "core.fsmonitor=false",
                "-c",
                f"core.hooksPath={os.devnull}",
                "-c",
                f"core.attributesFile={os.devnull}",
                "--git-dir",
                str(view),
                "--work-tree",
                str(workdir),
                *args,
            ],
            cwd=view,
            env={
                "PATH": os.defpath,
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_ATTR_NOSYSTEM": "1",
                "GIT_NO_REPLACE_OBJECTS": "1",
                "GIT_NO_LAZY_FETCH": "1",
                "GIT_TERMINAL_PROMPT": "0",
            },
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        with process:
            try:
                assert process.stdout is not None
                with selectors.DefaultSelector() as selector:
                    selector.register(process.stdout, selectors.EVENT_READ)
                    data = bytearray()
                    while len(data) <= capped_bytes:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0 or not selector.select(remaining):
                            return None
                        chunk = os.read(process.stdout.fileno(), capped_bytes + 1 - len(data))
                        if not chunk:
                            return (
                                bytes(data)
                                if process.wait(timeout=max(0.0, deadline - time.monotonic())) == 0
                                else None
                            )
                        data.extend(chunk)
                return None
            finally:
                with suppress(OSError):
                    os.killpg(process.pid, signal.SIGKILL)
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None


def _repo_metadata(workdir: Path) -> tuple[tuple[object, ...], Path, Path] | None:
    if workdir.resolve(strict=True) != workdir or not workdir.is_dir():
        return None
    marker = workdir / ".git"
    if marker.is_dir() and not marker.is_symlink():
        admin = common = marker
        link = None
    else:
        link = secure_read_bytes(workdir, marker, allowed_uids=None, max_bytes=4096)
        if link is None or not link.startswith(b"gitdir: "):
            return None
        admin = Path(os.fsdecode(link.removeprefix(b"gitdir: ").rstrip(b"\r\n")))
        # Jarvis uses an absolute link to a registered Git worktree. Refuse
        # arbitrary or redirected repository metadata and commondir links.
        if not admin.is_absolute() or admin.parent.name != "worktrees" or admin.parent.parent.name != ".git":
            return None
        if admin.resolve(strict=True) != admin or not admin.is_dir():
            return None
        common = admin.parent.parent
        shared = secure_read_bytes(admin, admin / "commondir", allowed_uids=None, max_bytes=32)
        reverse = secure_read_bytes(admin, admin / "gitdir", allowed_uids=None, max_bytes=4096)
        if shared != b"../..\n" or reverse != os.fsencode(marker) + b"\n":
            return None
    ident = tuple((info.st_dev, info.st_ino) for info in (path.stat() for path in (workdir, admin, common)))
    return (*ident, link), admin, common


def _snapshot_in_view(
    workdir: Path, view: Path, admin: Path, common: Path, *, deadline: float
) -> tuple[bytes, bool, bytes, bool] | None:
    # Use an independent, config-free Git directory, not the worktree's
    # discovery/config: repo filters, hooks, fsmonitor, helpers and includes
    # cannot run. Unsupported metadata and index formats fail closed.
    for name in ("HEAD", "index"):
        data = secure_read_bytes(admin, admin / name, allowed_uids=None, max_bytes=1024 if name == "HEAD" else 16 << 20)
        if data is None:
            return None
        (view / name).write_bytes(data)
    for name in ("objects", "refs", "packed-refs"):
        source = common / name
        if name == "packed-refs" and not os.path.lexists(source):
            continue
        if source.resolve(strict=True) != source:
            return None
        (view / name).symlink_to(source, target_is_directory=(name != "packed-refs"))

    tree = _git(workdir, view, ["rev-parse", "--verify", "HEAD^{tree}"], capped_bytes=65, deadline=deadline)
    if not tree or not _SHA.fullmatch(tree.strip()):
        return None
    commit = _git(workdir, view, ["rev-parse", "--verify", "HEAD^{commit}"], capped_bytes=65, deadline=deadline)
    if not commit or not _SHA.fullmatch(commit.strip()):
        return None
    dirty = _git(
        workdir,
        view,
        ["status", "--porcelain=v1", "-z", "--untracked-files=normal", "--ignore-submodules=all"],
        capped_bytes=128 * 1024,
        deadline=deadline,
    )
    if dirty is None:
        return None
    tracked = (
        _git(
            workdir,
            view,
            ["status", "--porcelain=v1", "-z", "--untracked-files=no", "--ignore-submodules=all"],
            capped_bytes=128 * 1024,
            deadline=deadline,
        )
        if dirty
        else b""
    )
    return (tree.strip(), bool(dirty), commit.strip(), bool(tracked)) if tracked is not None else None


def snapshot(
    workdir: Path, env: dict[str, str], *, expected: WorktreeSnapshot | None = None
) -> WorktreeSnapshot | None:
    try:
        metadata = _repo_metadata(workdir)
        if metadata is None or (expected is not None and metadata[0] != expected.identity):
            return None
        identity, admin, common = metadata
        deadline = time.monotonic() + _GIT_TIMEOUT
        with tempfile.TemporaryDirectory(prefix="agy-git-observe-", dir=env.get("TMPDIR")) as path:
            state = _snapshot_in_view(workdir, Path(path), admin, common, deadline=deadline)
        if state is None or _repo_metadata(workdir) != metadata:
            return None
        return WorktreeSnapshot(identity, *state)
    except (OSError, RuntimeError, ValueError):
        return None


def delivery_evidence(
    before: WorktreeSnapshot | None, after: WorktreeSnapshot | None, *, response_present: bool
) -> dict[str, Any]:
    state = patch = "unknown"
    if before is not None and after is not None and not before.dirty:
        tree_changed = before.tree != after.tree
        state = "changes_present" if tree_changed or after.dirty else "no_changes"
        patch = "observed" if tree_changed or after.tracked_dirty else "none"
    return {"worktree": state, "patch": patch, "response_present": response_present}
