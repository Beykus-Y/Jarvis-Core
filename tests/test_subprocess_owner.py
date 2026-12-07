from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import subprocess_owner_guard as owner_guard
from conftest import OwnedSubprocess


def wait_for_state(path: Path, *states: str, timeout: float = 5.0) -> dict[str, object]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            time.sleep(0.01)
            continue
        if state.get("state") in states:
            return state
        time.sleep(0.01)
    raise AssertionError(f"State {states!r} not observed in {path}: {path.read_text() if path.exists() else None}")


def wait_for_guard_exit(pid: int, state_path: Path, *, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    guard_path = os.fsencode(str(Path(__file__).with_name("subprocess_owner_guard.py")))
    state_argument = os.fsencode(str(state_path))
    while time.monotonic() < deadline:
        try:
            stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        process_state = stat.rsplit(")", 1)[1].strip().split()[0]
        if process_state == "Z":
            return
        try:
            arguments = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
        except FileNotFoundError:
            return
        if guard_path not in arguments or state_argument not in arguments:
            return
        time.sleep(0.01)
    raise AssertionError(f"Owned guard {pid} did not exit")


def child_command(started: Path, stopped: Path) -> list[str]:
    code = """
import signal, sys, time
from pathlib import Path
def stop(*_):
    Path(sys.argv[2]).write_text('stopped', encoding='utf-8')
    raise SystemExit(0)
signal.signal(signal.SIGTERM, stop)
Path(sys.argv[1]).write_text('started', encoding='utf-8')
while True:
    time.sleep(0.05)
"""
    return [sys.executable, "-c", code, str(started), str(stopped)]


def wait_for_file(path: Path, *, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and not path.exists():
        time.sleep(0.01)
    assert path.exists(), f"Timed out waiting for {path.name}"


def proc_state(pid: int) -> str | None:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    return stat.rsplit(")", 1)[1].strip().split()[0]


def wait_for_process_exit(pid: int, *, timeout: float = 5.0) -> str | None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        state = proc_state(pid)
        if state is None or state == "Z":
            return state
        time.sleep(0.01)
    raise AssertionError(f"Owned fixture descendant {pid} is still running (state={proc_state(pid)!r})")


def test_owner_pipe_close_stops_child_and_preserves_normal_cleanup(tmp_path: Path) -> None:
    started = tmp_path / "child-started"
    stopped = tmp_path / "child-stopped"
    state_path = tmp_path / "guard-state.json"
    owner = OwnedSubprocess(
        child_command(started, stopped),
        state_path=state_path,
        log_path=tmp_path / "child.log",
    )
    owner.start()
    try:
        running = wait_for_state(state_path, "running")
        wait_for_file(started)
        owner.stop()
        state = wait_for_state(state_path, "owner_closed")
        assert state["pid"] == running["pid"]
        assert state["returncode"] == 0
        assert stopped.exists()
    finally:
        owner.stop()


def test_force_stop_is_sent_to_guard_without_parent_group_signal(tmp_path: Path, monkeypatch) -> None:
    owner = OwnedSubprocess(
        [sys.executable, "-c", "import time; time.sleep(120)"],
        state_path=tmp_path / "guard-state.json",
        log_path=tmp_path / "child.log",
    )
    owner.start()
    wait_for_state(owner.state_path, "running")
    parent_group_signals: list[tuple[int, int]] = []

    def record_parent_group_signal(pgid: int, sig: int) -> None:
        parent_group_signals.append((pgid, sig))

    monkeypatch.setattr(os, "killpg", record_parent_group_signal)
    owner.stop(force=True)

    assert parent_group_signals == []
    state = wait_for_state(owner.state_path, "owner_closed")
    assert state["returncode"] == -signal.SIGKILL


def test_guard_kills_same_session_descendant_before_reaping_leader(tmp_path: Path) -> None:
    ready = tmp_path / "parent-ready"
    child_pid_file = tmp_path / "same-session-child.pid"
    child_ready = tmp_path / "same-session-child-ready"
    code = """
import signal, subprocess, sys, time
from pathlib import Path
child_code = "import signal,sys,time; from pathlib import Path; signal.signal(signal.SIGTERM, signal.SIG_IGN); Path(sys.argv[1]).write_text('ready'); time.sleep(120)"
child = subprocess.Popen([sys.executable, '-c', child_code, sys.argv[3]])
Path(sys.argv[1]).write_text(str(child.pid), encoding='utf-8')
deadline = time.monotonic() + 5
while not Path(sys.argv[3]).exists() and time.monotonic() < deadline:
    time.sleep(0.01)
assert Path(sys.argv[3]).exists()
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
Path(sys.argv[2]).write_text('ready', encoding='utf-8')
while True:
    time.sleep(0.05)
"""
    owner = OwnedSubprocess(
        [sys.executable, "-c", code, str(child_pid_file), str(ready), str(child_ready)],
        state_path=tmp_path / "guard-state.json",
        log_path=tmp_path / "child.log",
    )
    owner.start()
    try:
        wait_for_file(ready)
        child_pid = int(child_pid_file.read_text(encoding="utf-8"))
        owner.stop()
        state = wait_for_state(owner.state_path, "owner_closed")
        assert state["returncode"] == 0
        assert wait_for_process_exit(child_pid) in {None, "Z"}
    finally:
        owner.stop()


def test_parent_command_wait_blocks_instead_of_spinning() -> None:
    read_fd, write_fd = os.pipe()
    try:
        started_at = time.monotonic()
        assert owner_guard._read_parent_command(read_fd, timeout=0.05) is None
        assert time.monotonic() - started_at >= 0.04
    finally:
        os.close(read_fd)
        os.close(write_fd)


def test_reaped_guard_child_is_not_treated_as_owned_group(tmp_path: Path, monkeypatch) -> None:
    child = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
    child.wait(timeout=5)
    group_signals: list[tuple[int, int]] = []

    def record_group_signal(pgid: int, sig: int) -> None:
        group_signals.append((pgid, sig))

    monkeypatch.setattr(owner_guard.os, "killpg", record_group_signal)
    owner_guard._signal_group(child, signal.SIGTERM)

    assert group_signals == []


def test_final_state_write_error_does_not_resignal_reaped_child(tmp_path: Path, monkeypatch) -> None:
    read_fd, write_fd = os.pipe()
    state_path = tmp_path / "guard-state.json"
    original_write_state = owner_guard._write_state
    original_stop_group = owner_guard._stop_group
    stopped_pids: list[int] = []

    def record_stop_group(child: subprocess.Popen[bytes], *, force: bool = False) -> int:
        stopped_pids.append(child.pid)
        return original_stop_group(child, force=force)

    def fail_final_state(path: Path, value: dict[str, object]) -> None:
        if value.get("state") == "owner_closed":
            raise OSError("synthetic final-state write failure")
        original_write_state(path, value)

    monkeypatch.setattr(owner_guard, "_stop_group", record_stop_group)
    monkeypatch.setattr(owner_guard, "_write_state", fail_final_state)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "subprocess_owner_guard.py",
            str(read_fd),
            str(state_path),
            "--",
            sys.executable,
            "-c",
            "import time; time.sleep(120)",
        ],
    )
    result: list[int] = []
    guard_thread = threading.Thread(target=lambda: result.append(owner_guard.main()))
    guard_thread.start()
    try:
        wait_for_state(state_path, "running")
        os.close(write_fd)
        write_fd = -1
        guard_thread.join(timeout=5)
        assert not guard_thread.is_alive()
        assert result == [2]
        assert len(stopped_pids) == 1
        assert wait_for_state(state_path, "guard_error")["error_type"] == "OSError"
    finally:
        if write_fd >= 0:
            os.close(write_fd)
        if guard_thread.is_alive():
            guard_thread.join(timeout=15)


def test_owner_closed_before_guard_starts_does_not_spawn_child(tmp_path: Path) -> None:
    started = tmp_path / "child-started"
    state_path = tmp_path / "guard-state.json"
    read_fd, write_fd = os.pipe()
    guard_path = Path(__file__).with_name("subprocess_owner_guard.py")
    guard = subprocess.Popen(
        [
            sys.executable,
            str(guard_path),
            str(read_fd),
            str(state_path),
            "--",
            *child_command(started, tmp_path / "stopped"),
        ],
        pass_fds=(read_fd,),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    os.close(read_fd)
    os.close(write_fd)
    try:
        assert guard.wait(timeout=5) == 0
        state = wait_for_state(state_path, "owner_closed_before_start")
        assert state == {"state": "owner_closed_before_start"}
        assert not started.exists()
    finally:
        if guard.poll() is None:
            guard.kill()
            guard.wait(timeout=5)


def test_abrupt_test_owner_exit_during_setup_reaps_owned_child(tmp_path: Path) -> None:
    state_path = tmp_path / "guard-state.json"
    metadata_path = tmp_path / "owner.json"
    started = tmp_path / "child-started"
    stopped = tmp_path / "child-stopped"
    test_directory = Path(__file__).parent
    source_directory = test_directory.parent / "src"
    owner_code = """
import json, sys, time
from pathlib import Path
from conftest import OwnedSubprocess
state_path, metadata_path, log_path, started, stopped = map(Path, sys.argv[1:6])
child_code = "import signal,sys,time; from pathlib import Path; signal.signal(signal.SIGTERM, lambda *_: (Path(sys.argv[2]).write_text('stopped'), sys.exit(0))); Path(sys.argv[1]).write_text('started'); time.sleep(120)"
owned = OwnedSubprocess([sys.executable, '-c', child_code, str(started), str(stopped)], state_path=state_path, log_path=log_path)
owned.start()
metadata_path.write_text(json.dumps({'guard_pid': owned.guard_pid}), encoding='utf-8')
while True:
    time.sleep(1)
"""
    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "PYTHONPATH": os.pathsep.join((str(test_directory), str(source_directory))),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    owner_process = subprocess.Popen(
        [
            sys.executable,
            "-c",
            owner_code,
            str(state_path),
            str(metadata_path),
            str(tmp_path / "owner.log"),
            str(started),
            str(stopped),
        ],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )
    try:
        deadline = time.monotonic() + 5
        while not metadata_path.exists() and owner_process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert metadata_path.exists(), "test owner did not finish subprocess setup"
        guard_pid = int(json.loads(metadata_path.read_text(encoding="utf-8"))["guard_pid"])
        # This SIGKILL targets only the isolated owner process created above, simulating pytest dying before teardown.
        owner_process.kill()
        owner_process.wait(timeout=5)
        state = wait_for_state(state_path, "owner_closed_before_start", "owner_closed")
        if state["state"] == "owner_closed":
            assert state["returncode"] is not None
            if started.exists():
                assert stopped.exists()
        else:
            assert not started.exists()
        wait_for_guard_exit(guard_pid, state_path)
    finally:
        if owner_process.poll() is None:
            owner_process.kill()
            owner_process.wait(timeout=5)
