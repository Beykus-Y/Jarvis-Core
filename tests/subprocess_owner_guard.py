"""Test-only parent-lifetime guard for subprocess fixtures."""

from __future__ import annotations

import json
import os
import select
import signal
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path


def _write_state(path: Path, value: dict[str, object]) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value), encoding="utf-8")
    temporary.replace(path)


def _read_parent_command(fd: int, *, timeout: float = 0.0) -> bytes | None:
    readable, _, _ = select.select([fd], [], [], timeout)
    if not readable:
        return None
    return os.read(fd, 1)


def _observe_exit(process: subprocess.Popen[bytes]) -> int | None:
    """Observe without reaping so the process-group id cannot be reused before cleanup."""
    if process.returncode is not None:
        return process.returncode
    if not hasattr(os, "waitid"):
        return None
    info = os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
    if info is None or info.si_pid == 0:
        return None
    if info.si_code == os.CLD_EXITED:
        return info.si_status
    return -info.si_status


def _owns_process_group(process: subprocess.Popen[bytes]) -> bool:
    """Prove the unreaped session leader still owns the group before signaling it."""
    if process.returncode is not None:
        return False
    try:
        return os.getpgid(process.pid) == process.pid and os.getsid(process.pid) == process.pid
    except ProcessLookupError:
        return False


def _signal_group(process: subprocess.Popen[bytes], sig: int) -> None:
    if _owns_process_group(process):
        with suppress(ProcessLookupError):
            os.killpg(process.pid, sig)


def _kill_leader(process: subprocess.Popen[bytes]) -> None:
    """Kill only the guard's direct child for supervisor crash-recovery tests."""
    with suppress(ProcessLookupError):
        process.kill()


def _stop_group(process: subprocess.Popen[bytes], *, force: bool = False) -> int:
    _signal_group(process, signal.SIGKILL if force else signal.SIGTERM)
    if force:
        return process.wait(timeout=5)
    # Keep the Popen leader unreaped while TERM is handled and while giving its
    # same-session children a short tail after leader exit. This lets the guard
    # safely kill descendants which ignore TERM before the PGID can be reused.
    # Fixture CLIs launch provider jobs in separate sessions; those sessions
    # remain outside this guard's ownership boundary.
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if _observe_exit(process) is not None:
            time.sleep(0.2)
            break
        time.sleep(min(0.05, max(0, deadline - time.monotonic())))
    _signal_group(process, signal.SIGKILL)
    return process.wait(timeout=5)


def main() -> int:
    owner_fd = int(sys.argv[1])
    state_path = Path(sys.argv[2])
    argv = sys.argv[4:]
    child: subprocess.Popen[bytes] | None = None
    try:
        # The owner may die after starting this guard but before this process spawns its target.
        command = _read_parent_command(owner_fd)
        if command == b"":
            _write_state(state_path, {"state": "owner_closed_before_start"})
            return 0

        child = subprocess.Popen(argv, stdin=subprocess.DEVNULL, start_new_session=True, close_fds=True)
        _write_state(state_path, {"state": "running", "pid": child.pid})
        force = command == b"F"
        if command == b"K":
            _kill_leader(child)
        exit_status: int | None = None
        while True:
            observed = _observe_exit(child)
            if observed is not None and observed != exit_status:
                exit_status = observed
                _write_state(
                    state_path,
                    {"state": "child_exited", "pid": child.pid, "returncode": exit_status},
                )
            command = _read_parent_command(owner_fd, timeout=0.05)
            if command == b"K":
                _kill_leader(child)
            elif command == b"F":
                force = True
                break
            elif command == b"":
                break

        child_pid = child.pid
        returncode = _stop_group(child, force=force)
        child = None
        _write_state(
            state_path,
            {"state": "owner_closed", "pid": child_pid, "returncode": returncode},
        )
        return 0
    except BaseException as exc:  # noqa: BLE001 - the guard must clean up even on an unexpected setup error.
        if child is not None:
            owned_child = child
            child = None
            with suppress(OSError, subprocess.TimeoutExpired):
                _stop_group(owned_child)
        with suppress(OSError):
            _write_state(state_path, {"state": "guard_error", "error_type": type(exc).__name__})
        return 2
    finally:
        os.close(owner_fd)


if __name__ == "__main__":
    raise SystemExit(main())
