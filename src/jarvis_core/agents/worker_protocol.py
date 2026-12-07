"""Filesystem protocol between the trusted control supervisor and the executor worker.

The worker runs under a separate UID and never receives the control SQLite path,
secrets key, OAuth environment, or webhook secrets. Only task specs, worktrees,
and per-task artifacts cross this boundary.

The spool directory is writable by the executor group, so control must never
follow symlinks or trust worker-controlled paths. All reads/writes below use
openat-style traversal with O_NOFOLLOW, regular-file checks, owner checks, and
size bounds.
"""

from __future__ import annotations

import json
import os
from contextlib import suppress
from pathlib import Path
from typing import Any

from .util import (
    has_symlink_component,
    safe_child_path,
    secure_atomic_write,
    secure_read_json,
)


class WorkerProtocolError(ValueError):
    pass


def atomic_write_json(
    path: Path,
    payload: dict[str, Any],
    *,
    root: Path | None = None,
    mode: int = 0o640,
) -> None:
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if root is not None:
        secure_atomic_write(root, path, data, mode=mode)
        return
    _secure_write_fallback(path, data, mode)


def write_text_atomic(
    path: Path,
    text: str,
    *,
    root: Path | None = None,
    mode: int = 0o640,
) -> None:
    data = text.encode("utf-8")
    if root is not None:
        secure_atomic_write(root, path, data, mode=mode)
        return
    _secure_write_fallback(path, data, mode)


def _secure_write_fallback(path: Path, data: bytes, mode: int) -> None:
    parent = path.parent
    parent.mkdir(mode=0o2770, parents=True, exist_ok=True)
    with suppress(OSError):
        os.chmod(parent, 0o2770)
    # Legacy path-based fallback for local tests; callers with a worker root
    # must pass root= so the openat implementation is used.
    for _attempt in range(16):
        temporary = path.with_name(f".{path.name}.tmp-{os.urandom(8).hex()}")
        try:
            fd = os.open(
                temporary,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                mode,
            )
        except FileExistsError:
            continue
        break
    else:
        raise OSError("could not allocate a temporary file")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        with suppress(OSError):
            os.unlink(temporary)


def read_json(
    path: Path,
    *,
    root: Path | None = None,
    allowed_uids: set[int] | None = None,
    max_bytes: int = 1024 * 1024,
) -> dict[str, Any] | None:
    if root is not None:
        return secure_read_json(root, path, allowed_uids=allowed_uids, max_bytes=max_bytes)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _reject_symlinks(spec: dict[str, Any], root: Path, key: str) -> None:
    if has_symlink_component(root, Path(spec[key])):
        raise WorkerProtocolError(f"{key} contains a symlink")


def validate_spec_paths(spec: dict[str, Any], worker_root: Path, *, require_argv: bool = True) -> None:
    root = worker_root.resolve()
    required = (
        "task_dir",
        "cwd",
        "stdout_path",
        "stderr_path",
        "session_export_path",
        "cancel_path",
        "heartbeat_path",
        "started_path",
        "status_path",
    )
    for key in required:
        value = spec.get(key)
        if not isinstance(value, str) or not value:
            raise WorkerProtocolError(f"missing worker spec field: {key}")
        path = Path(value).resolve()
        try:
            path.relative_to(root)
        except ValueError as exc:
            raise WorkerProtocolError(f"{key} escapes the worker root") from exc
        _reject_symlinks(spec, root, key)
    cwd = Path(spec["cwd"]).resolve()
    try:
        cwd.relative_to(root)
    except ValueError as exc:
        raise WorkerProtocolError("work directory escapes the worker root") from exc
    if not cwd.is_dir():
        raise WorkerProtocolError("work directory does not exist")
    if require_argv:
        argv = spec.get("argv")
        if not isinstance(argv, list) or not argv or not all(isinstance(item, str) for item in argv):
            raise WorkerProtocolError("worker argv is invalid")
    if not isinstance(spec.get("timeout_seconds"), int) or spec["timeout_seconds"] <= 0:
        raise WorkerProtocolError("worker timeout is invalid")


def build_spec(
    *,
    task: dict[str, Any],
    argv: list[str],
    cwd: Path,
    task_dir: Path,
    timeout_seconds: int,
) -> dict[str, Any]:
    return {
        "task_id": task["id"],
        "run_id": task["run_id"],
        "executor": task.get("executor") or "opencode",
        "provider": task.get("provider"),
        "subscription": task.get("subscription"),
        "model": task.get("model"),
        "base_sha": task.get("base_sha"),
        **({"expected_result": task["expected_result"]} if "expected_result" in task else {}),
        "argv": argv,
        "cwd": str(cwd),
        "task_dir": str(task_dir),
        "timeout_seconds": timeout_seconds,
        "stdout_path": str(task_dir / "stdout.log"),
        "stderr_path": str(task_dir / "stderr.log"),
        "session_export_path": str(task_dir / "session.json"),
        "cancel_path": str(task_dir / "cancel"),
        "heartbeat_path": str(task_dir / "heartbeat"),
        "started_path": str(task_dir / "started.json"),
        "status_path": str(task_dir / "status.json"),
        "spec_path": str(task_dir / "launch.json"),
        "unit": f"jarvis-agent-{task['id']}",
    }


def task_dir(worker_root: Path, task_id: str) -> Path:
    return safe_child_path(worker_root / "tasks", task_id)


def write_cancel(root: Path, task_dir_path: Path, reason: str) -> None:
    write_text_atomic(task_dir_path / "cancel", reason + "\n", root=root, mode=0o660)
