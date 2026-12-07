"""Test-only parent-lifetime guard for subprocess fixtures."""

from __future__ import annotations

import json
import os
import select
import signal
import subprocess
import sys
from contextlib import suppress
from pathlib import Path


def _write_state(path: Path, value: dict[str, object]) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value), encoding="utf-8")
    temporary.replace(path)


def _parent_closed(fd: int) -> bool:
    readable, _, _ = select.select([fd], [], [], 0)
    if not readable:
        return False
    return os.read(fd, 1) == b""


def _observe_exit(pid: int) -> int | None:
    """Observe without reaping so the process-group id cannot be reused before cleanup."""
    if not hasattr(os, "waitid"):
        return None
    info = os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
    if info is None or info.si_pid == 0:
        return None
    if info.si_code == os.CLD_EXITED:
        return info.si_status
    return -info.si_status


def _stop_group(process: subprocess.Popen[bytes]) -> int:
    with suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGTERM)
    try:
        return process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        return process.wait(timeout=5)


def main() -> int:
    owner_fd = int(sys.argv[1])
    state_path = Path(sys.argv[2])
    argv = sys.argv[4:]
    child: subprocess.Popen[bytes] | None = None
    try:
        # The owner may die after starting this guard but before this process spawns its target.
        if _parent_closed(owner_fd):
            _write_state(state_path, {"state": "owner_closed_before_start"})
            return 0

        child = subprocess.Popen(argv, stdin=subprocess.DEVNULL, start_new_session=True, close_fds=True)
        _write_state(state_path, {"state": "running", "pid": child.pid})
        exit_status: int | None = None
        while True:
            observed = _observe_exit(child.pid)
            if observed is not None and observed != exit_status:
                exit_status = observed
                _write_state(
                    state_path,
                    {"state": "child_exited", "pid": child.pid, "returncode": exit_status},
                )
            readable, _, _ = select.select([owner_fd], [], [], 0.05)
            if readable and os.read(owner_fd, 1) == b"":
                break

        returncode = _stop_group(child)
        _write_state(
            state_path,
            {"state": "owner_closed", "pid": child.pid, "returncode": returncode},
        )
        return 0
    except BaseException as exc:  # noqa: BLE001 - the guard must clean up even on an unexpected setup error.
        if child is not None:
            with suppress(OSError, subprocess.TimeoutExpired):
                _stop_group(child)
        with suppress(OSError):
            _write_state(state_path, {"state": "guard_error", "error_type": type(exc).__name__})
        return 2
    finally:
        os.close(owner_fd)


if __name__ == "__main__":
    raise SystemExit(main())
