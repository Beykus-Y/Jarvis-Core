"""Filesystem protocol between the trusted control supervisor and the executor worker.

The worker runs under a separate UID and never receives the control SQLite path,
secrets key, OAuth environment, or webhook secrets. Only task specs, worktrees,
and per-task artifacts cross this boundary.
"""

from __future__ import annotations

import json
import os
from contextlib import suppress
from pathlib import Path
from typing import Any

from .util import safe_child_path


class WorkerProtocolError(ValueError):
    pass


def atomic_write_json(path: Path, payload: dict[str, Any], *, mode: int = 0o640) -> None:
    path.parent.mkdir(mode=0o2770, parents=True, exist_ok=True)
    with suppress(OSError):
        os.chmod(path.parent, 0o2770)
    temporary = path.with_name(path.name + ".tmp")
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        with suppress(OSError):
            os.unlink(temporary)


def read_json(path: Path) -> dict[str, Any] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def write_text_atomic(path: Path, text: str, *, mode: int = 0o640) -> None:
    path.parent.mkdir(mode=0o2770, parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        with suppress(OSError):
            os.unlink(temporary)


def validate_spec_paths(spec: dict[str, Any], worker_root: Path) -> None:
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
    cwd = Path(spec["cwd"]).resolve()
    try:
        cwd.relative_to(root)
    except ValueError as exc:
        raise WorkerProtocolError("work directory escapes the worker root") from exc
    if not cwd.is_dir():
        raise WorkerProtocolError("work directory does not exist")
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


def write_cancel(task_dir_path: Path, reason: str) -> None:
    write_text_atomic(task_dir_path / "cancel", reason + "\n", mode=0o660)
