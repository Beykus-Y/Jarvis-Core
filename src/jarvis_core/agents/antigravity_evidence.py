"""Small, read-only worktree evidence independent of the model's claims."""

from __future__ import annotations

import os
import re
import selectors
import signal
import subprocess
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
    identity: tuple[int, int, bytes | None]
    tree: bytes
    dirty: bool


def _git(
    workdir: Path, env: dict[str, str], args: list[str], *, capped_bytes: int, deadline: float, output_is_flag=False
) -> bytes | None:
    try:
        process = subprocess.Popen(
            ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-C", str(workdir), *args],
            cwd=workdir,
            env={**env, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"},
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
                        if output_is_flag:
                            return b"1"
                        data.extend(chunk)
                return None
            finally:
                with suppress(OSError):
                    os.killpg(process.pid, signal.SIGKILL)
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None


def _identity(workdir: Path) -> tuple[int, int, bytes | None] | None:
    try:
        if workdir.resolve() != workdir or not workdir.is_dir():
            return None
        info = workdir.stat()
        marker = workdir / ".git"
        if marker.is_dir() and not marker.is_symlink():
            link = None
        else:
            link = secure_read_bytes(workdir, marker, allowed_uids=None, max_bytes=4096)
            if link is None or not link.startswith(b"gitdir: "):
                return None
        return info.st_dev, info.st_ino, link
    except (OSError, RuntimeError, ValueError):
        return None


def snapshot(
    workdir: Path, env: dict[str, str], *, expected: WorktreeSnapshot | None = None
) -> WorktreeSnapshot | None:
    identity = _identity(workdir)
    if identity is None or (expected is not None and identity != expected.identity):
        return None
    deadline = time.monotonic() + _GIT_TIMEOUT
    tree = _git(workdir, env, ["rev-parse", "--verify", "HEAD^{tree}"], capped_bytes=65, deadline=deadline)
    if not tree or not _SHA.fullmatch(tree.strip()):
        return None
    dirty = _git(
        workdir,
        env,
        ["status", "--porcelain=v1", "-z", "--untracked-files=normal", "--ignore-submodules=dirty"],
        capped_bytes=1,
        deadline=deadline,
        output_is_flag=True,
    )
    if dirty is None:
        return None
    return WorktreeSnapshot(identity, tree.strip(), bool(dirty))


def delivery_evidence(
    before: WorktreeSnapshot | None, after: WorktreeSnapshot | None, *, response_present: bool
) -> dict[str, Any]:
    state = "unknown"
    if before is not None and after is not None and not before.dirty:
        state = "changes_present" if before.tree != after.tree or after.dirty else "no_changes"
    return {"worktree": state, "response_present": response_present}
