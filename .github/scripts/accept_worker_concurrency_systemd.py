#!/usr/bin/env python3
"""Disposable, systemd-backed acceptance for isolated worker concurrency.

This intentionally runs only on a fresh GitHub-hosted Ubuntu 22.04 runner.
It installs a temporary system slice with the same aggregate limits as the
documented worker slice, then exercises the installed worker CLI against four
local fake OpenCode tasks. It never contacts a provider or a deployed service.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

TIMEOUT_SECONDS = 45
SLICE_NAME = "jarvisworkers.slice"
SLICE_FILE = Path("/run/systemd/system/jarvisworkers.slice")
CGROUP_PATH = "/jarvisworkers.slice"
CGROUP_SLICE = Path("/sys/fs/cgroup/jarvisworkers.slice")
MAX_MEMORY_BYTES = 2 * 1024**3


def command(args: list[str], *, timeout: int = 15, check: bool = True) -> str:
    result = subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)
    if check and result.returncode:
        raise RuntimeError(f"command failed ({result.returncode}): {Path(args[0]).name}")
    return result.stdout.strip()


def cleanup_command(args: list[str]) -> None:
    try:
        subprocess.run(args, capture_output=True, text=True, timeout=15, check=False)
    except (OSError, subprocess.TimeoutExpired):
        print(f"WARN: cleanup action did not complete: {Path(args[0]).name}", file=sys.stderr)


def require_disposable_runner() -> None:
    if os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
        raise RuntimeError("requires a disposable GitHub-hosted Actions runner")
    if os.geteuid() != 0:
        raise RuntimeError("requires root inside the disposable runner")
    if sys.version_info[:2] != (3, 10):
        raise RuntimeError("requires CPython 3.10")
    if Path("/etc/os-release").read_text().find('VERSION_ID="22.04"') < 0:
        raise RuntimeError("requires Ubuntu 22.04")
    if Path("/proc/1/comm").read_text().strip() != "systemd" or not Path("/run/systemd/system").is_dir():
        raise RuntimeError("systemd is not the active PID 1")
    # A manager response is enough; transient global "degraded" is expected
    # on some hosted images and does not mean the manager API is unavailable.
    if not command(["systemctl", "show", "--property=Version", "--value"]):
        raise RuntimeError("systemd manager API did not respond")
    # systemd may report an implicit, not-yet-running slice as loaded just
    # because it was queried. Reject concrete file/cgroup collisions instead.
    if SLICE_FILE.exists():
        raise RuntimeError("fixed acceptance slice file already exists; refusing collision")
    if CGROUP_SLICE.exists():
        raise RuntimeError("fixed acceptance slice cgroup already exists; refusing collision")
    if not Path("/sys/fs/cgroup/cgroup.controllers").is_file():
        raise RuntimeError("unified cgroup v2 is unavailable")


def wait_for(predicate, message: str, *, timeout: float = TIMEOUT_SECONDS) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.1)
    raise RuntimeError(f"timed out waiting for {message}")


def read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def pid_is_running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def check_limits(control_group: str, pids: list[int]) -> None:
    if not control_group.startswith(f"{CGROUP_PATH}/"):
        raise RuntimeError("worker service is outside the shared system worker slice")
    cpu_values = (CGROUP_SLICE / "cpu.max").read_text(encoding="ascii").split()
    memory_raw = (CGROUP_SLICE / "memory.max").read_text(encoding="ascii").strip()
    if len(cpu_values) != 2 or cpu_values[0] == "max":
        raise RuntimeError("shared worker slice has no finite CPU limit")
    quota, period = int(cpu_values[0]), int(cpu_values[1])
    if quota <= 0 or period <= 0 or quota * 1000 > 2000 * period:
        raise RuntimeError("shared worker slice exceeds 200% CPU")
    if memory_raw == "max" or int(memory_raw) > MAX_MEMORY_BYTES:
        raise RuntimeError("shared worker slice exceeds 2 GiB memory")
    for pid in pids:
        entries = Path(f"/proc/{pid}/cgroup").read_text(encoding="ascii").splitlines()
        unified = [line.split(":", 2)[2] for line in entries if line.startswith("0::")]
        if len(unified) != 1 or not unified[0].startswith(f"{CGROUP_PATH}/"):
            raise RuntimeError("fake OpenCode child escaped the shared worker slice")


def write_json(path: Path, value: dict) -> None:
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    data = json.dumps(value, separators=(",", ":"), sort_keys=True).encode("utf-8")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o640)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def test_cgroup_gate_negative_cases() -> None:
    """Exercise path and over-budget rejection through the implementation gate."""
    from jarvis_core.agents import worker_admission

    gate = worker_admission.check_system_worker_cgroup
    expected_slice = getattr(worker_admission, "SYSTEM_SLICE", None)
    if str(expected_slice) != CGROUP_PATH:
        raise RuntimeError("worker cgroup gate does not match the verified root worker slice")

    def decide(cgroup_path: str, cpu: str, memory: str):
        with tempfile.TemporaryDirectory(prefix="jarvis-cgroup-gate-") as temporary:
            fake_root = Path(temporary)
            slice_dir = fake_root / "jarvisworkers.slice"
            process_dir = slice_dir / "fixture.service"
            process_dir.mkdir(parents=True)
            (fake_root / "cgroup.controllers").write_text("cpu memory pids\n", encoding="ascii")
            (slice_dir / "cpu.max").write_text(cpu, encoding="ascii")
            (slice_dir / "memory.max").write_text(memory, encoding="ascii")
            return gate(cgroup_text=f"0::{cgroup_path}\n", cgroup_root=fake_root)

    wrong_sibling = decide("/system.slice/jarvisworkers.slice/fixture.service", "200000 100000", str(MAX_MEMORY_BYTES))
    if wrong_sibling.allowed:
        raise RuntimeError("worker cgroup gate accepted the wrong slice path")
    cpu_over = decide(f"{CGROUP_PATH}/fixture.service", "300000 100000", str(MAX_MEMORY_BYTES))
    if cpu_over.allowed:
        raise RuntimeError("worker cgroup gate accepted CPU above the shared budget")
    memory_over = decide(f"{CGROUP_PATH}/fixture.service", "200000 100000", str(MAX_MEMORY_BYTES + 1))
    if memory_over.allowed:
        raise RuntimeError("worker cgroup gate accepted memory above the shared budget")
    print("PASS: wrong-sibling path, CPU over-budget, and memory over-budget are each rejected")


def make_fake_opencode(path: Path) -> None:
    path.write_text(
        """#!/usr/bin/env python3
import json, os, signal, sys, time
from pathlib import Path

if len(sys.argv) > 1 and sys.argv[1] == "api":
    print(json.dumps({"data": {"budgets": []}}))
    raise SystemExit(0)
if len(sys.argv) > 1 and sys.argv[1] == "session":
    print(json.dumps({"id": "fixture-session"}))
    raise SystemExit(0)
if len(sys.argv) > 1 and sys.argv[1] == "run":
    task_id = Path.cwd().name
    root = Path.cwd().parents[1]
    active = root / "active" / task_id
    active.write_text(str(os.getpid()))
    def stop(_signum, _frame):
        active.unlink(missing_ok=True)
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, stop)
    print(json.dumps({"type":"step_start","sessionID":"fixture","part":{"type":"step-start"}}), flush=True)
    while not (root / "release" / task_id).exists():
        time.sleep(0.05)
    print(json.dumps({"type":"text","sessionID":"fixture","part":{"type":"text","text":"fixture-ok"}}), flush=True)
    print(json.dumps({"type":"step_finish","sessionID":"fixture","part":{"type":"step-finish","reason":"stop","cost":0.0,"tokens":{"input":0,"output":0}}}), flush=True)
    active.unlink(missing_ok=True)
    raise SystemExit(0)
print(json.dumps({"error":"unsupported fixture invocation"}))
raise SystemExit(2)
""",
        encoding="utf-8",
    )
    path.chmod(0o755)


def prepare_tasks(root: Path, fake: Path, ids: list[str]) -> None:
    tasks = root / "tasks"
    worktrees = root / "worktrees"
    tasks.mkdir(mode=0o770)
    worktrees.mkdir(mode=0o770)
    for task_id in ids:
        task_dir = tasks / task_id
        task_dir.mkdir(mode=0o770)
        cwd = worktrees / task_id
        cwd.mkdir(mode=0o770)
        (cwd / "README.md").write_text(f"fixture worktree {task_id}\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q"], cwd=cwd, check=True, capture_output=True)
        spec = {
            "task_id": task_id,
            "run_id": f"run-{task_id}",
            "provider": "fixture",
            "subscription": None,
            "model": "fixture/model",
            "argv": [str(fake), "run", "--standalone", "--auto", "--format", "json", "--model", "fixture/model"],
            "cwd": str(cwd),
            "task_dir": str(task_dir),
            "timeout_seconds": 120,
            "stdout_path": str(task_dir / "stdout.log"),
            "stderr_path": str(task_dir / "stderr.log"),
            "session_export_path": str(task_dir / "session.json"),
            "cancel_path": str(task_dir / "cancel"),
            "heartbeat_path": str(task_dir / "heartbeat"),
            "started_path": str(task_dir / "started.json"),
            "status_path": str(task_dir / "status.json"),
            "spec_path": str(task_dir / "launch.json"),
            "unit": f"jarvis-agent-{task_id}",
        }
        write_json(task_dir / "launch.json", spec)


def main() -> int:
    require_disposable_runner()
    token = uuid.uuid4().hex[:10]
    unit = f"jarvis-worker-acceptance-{token}.service"
    root = Path(tempfile.mkdtemp(prefix="jarvis-worker-acceptance-", dir="/tmp"))
    slice_created = False
    worker_started = False
    try:
        for name in ("active", "release"):
            (root / name).mkdir(mode=0o770)
        fake = root / "fake-opencode"
        make_fake_opencode(fake)
        ids = ["accept-1", "accept-2", "accept-3", "accept-4"]
        prepare_tasks(root, fake, ids)
        # The worker consumes the same bounded control lease as the supervisor.
        # Three slots are requested while the binary itself permits up to four.
        expires_at = (datetime.now(timezone.utc) + timedelta(seconds=25)).isoformat().replace("+00:00", "Z")
        write_json(root / "worker-capacity.json", {"capacity": 3, "expires_at": expires_at})
        test_cgroup_gate_negative_cases()

        fd = os.open(SLICE_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write("[Unit]\nDescription=Disposable Jarvis worker acceptance slice\n\n[Slice]\nCPUQuota=200%\nMemoryMax=2G\nTasksMax=512\n")
        slice_created = True
        command(["systemctl", "daemon-reload"])
        command(["systemctl", "start", SLICE_NAME])
        cgroup_path = command(["systemctl", "show", "--property=ControlGroup", "--value", SLICE_NAME])
        if cgroup_path != CGROUP_PATH:
            raise RuntimeError(f"systemd slice path mismatch: expected {CGROUP_PATH}, got {cgroup_path or 'empty'}")

        env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": str(root / "home"),
            "JARVIS_WORKER_ROOT": str(root),
            "JARVIS_WORKER_MAX_CONCURRENCY": "4",
            "JARVIS_WORKER_POLL_SECONDS": "0.05",
            "JARVIS_WORKER_HEARTBEAT_SECONDS": "1",
            "JARVIS_WORKER_CANCEL_GRACE_SECONDS": "2",
            "JARVIS_WORKER_CPU_LIMIT": "2",
            "JARVIS_WORKER_MEMORY_LIMIT_MB": "2048",
            "JARVIS_CONTROL_UID": "0",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        Path(env["HOME"]).mkdir(mode=0o700)
        args = ["systemd-run", "--quiet", "--collect", f"--unit={unit.removesuffix('.service')}", f"--slice={SLICE_NAME}", "--property=Type=simple", "--property=KillMode=control-group", "--property=Restart=no"]
        args.extend(f"--setenv={key}={value}" for key, value in env.items())
        args.extend([sys.executable, "-m", "jarvis_core.cli", "agent-worker", "--worker-root", str(root)])
        if command(["systemctl", "show", "--property=LoadState", "--value", unit], check=False) == "loaded":
            raise RuntimeError("randomized worker unit name collision; refusing to stop an existing unit")
        worker_started = True
        command(args)
        control_group = command(["systemctl", "show", "--property=ControlGroup", "--value", unit])

        state_file = root / "worker-state.json"
        active_dir = root / "active"
        wait_for(
            lambda: len(list(active_dir.iterdir())) == 3
            and read_json(state_file).get("capacity") == 3
            and ids[3] in read_json(state_file).get("queued_task_ids", []),
            "three live tasks and the fourth queued",
        )
        active_pids = [int(path.read_text(encoding="ascii")) for path in active_dir.iterdir()]
        check_limits(control_group, active_pids)

        # Free exactly one occupied slot through normal task cancellation.
        (root / "tasks" / ids[0] / "cancel").write_text("fixture_cancel\n", encoding="ascii")
        wait_for(lambda: read_json(root / "tasks" / ids[0] / "status.json").get("state") == "cancelled", "one task cancellation")
        wait_for(lambda: (root / "active" / ids[3]).is_file(), "fourth task to enter the released slot")
        survivors = [ids[1], ids[2], ids[3]]
        if not all((active_dir / task_id).is_file() for task_id in survivors):
            raise RuntimeError("cancelling one task stopped a neighboring task")
        survivor_pids = [int((active_dir / task_id).read_text(encoding="ascii")) for task_id in survivors]
        if not all(pid_is_running(pid) for pid in survivor_pids):
            raise RuntimeError("a neighboring fake OpenCode process exited during cancellation")
        check_limits(control_group, survivor_pids)

        for task_id in survivors:
            (root / "release" / task_id).touch()
        wait_for(
            lambda: all(read_json(root / "tasks" / task_id / "status.json").get("state") == "completed" for task_id in survivors),
            "all remaining tasks to complete",
        )
        print("PASS: 3 concurrent fake OpenCode tasks ran under one shared 200% CPU / 2 GiB system slice")
        print("PASS: fourth task stayed queued until a slot was released; cancelling one task left peers alive")
        return 0
    finally:
        if worker_started:
            cleanup_command(["systemctl", "stop", unit])
            cleanup_command(["systemctl", "reset-failed", unit])
        if slice_created:
            cleanup_command(["systemctl", "stop", SLICE_NAME])
            SLICE_FILE.unlink(missing_ok=True)
            cleanup_command(["systemctl", "daemon-reload"])
            cleanup_command(["systemctl", "reset-failed", SLICE_NAME])
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:  # safe, bounded harness diagnostics; no child stderr dumps
        print(f"FAIL: {type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(1)
