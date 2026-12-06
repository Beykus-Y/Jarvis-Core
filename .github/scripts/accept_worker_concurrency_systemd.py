#!/usr/bin/env python3
"""Disposable, systemd-backed acceptance for isolated worker concurrency.

This intentionally runs only on a fresh GitHub-hosted Ubuntu 22.04 runner.
It installs a temporary system slice with the same aggregate limits as the
documented worker slice, then exercises the installed worker CLI against four
local fake OpenCode tasks. It never contacts a provider or a deployed service.
"""

from __future__ import annotations

import grp
import json
import os
import pwd
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

from worker_memory_admission_fixture import (
    AdmissionEvidence,
    SyntheticReserve,
    assert_queued_without_provider_spawn,
    assert_stale_reservation_did_not_spawn,
    evidence_from_markers,
)

from jarvis_core.agents.worker_reservation import (
    make_reservation_request,
    read_reservation_ack,
    read_reservation_request,
    write_reservation_request,
)

TIMEOUT_SECONDS = 45
SLICE_NAME = "jarvisworkers.slice"
SLICE_FILE = Path("/run/systemd/system/jarvisworkers.slice")
CGROUP_PATH = "/jarvisworkers.slice"
CGROUP_SLICE = Path("/sys/fs/cgroup/jarvisworkers.slice")
MAX_MEMORY_BYTES = 2 * 1024**3
CONTROL_USER = "jarvis-core"
WORKER_USER = "jarvis-exec"
WORKER_GROUP = "jarvis-worker"


def command(args: list[str], *, timeout: int = 15, check: bool = True) -> str:
    result = subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)
    if check and result.returncode:
        raise RuntimeError(f"command failed ({result.returncode}): {Path(args[0]).name}")
    return result.stdout.strip()


def cleanup_command(args: list[str]) -> None:
    try:
        subprocess.run(args, capture_output=True, text=True, timeout=45, check=False)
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


def process_state(pid: int) -> str:
    """Return only a bounded kernel process state, never command-line data."""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
    except OSError:
        return "absent"
    tail = raw.rsplit(")", 1)[-1].strip().split()
    return f"{tail[0]}:ppid={tail[1]}" if len(tail) > 1 else "unknown"


def cgroup_observation_allowed(group_path: str, cpu_max: str, memory_max: str) -> bool:
    """Validate cgroup membership and configured ceilings, not available RAM."""
    if not group_path.startswith(f"{CGROUP_PATH}/"):
        return False
    cpu_values = cpu_max.split()
    if len(cpu_values) != 2 or cpu_values[0] == "max":
        return False
    try:
        quota, period = int(cpu_values[0]), int(cpu_values[1])
        memory = int(memory_max)
    except ValueError:
        return False
    return quota > 0 and period > 0 and quota * 1000 <= 2000 * period and 0 < memory <= MAX_MEMORY_BYTES


def check_limits(control_group: str, pids: list[int]) -> None:
    cpu_max = (CGROUP_SLICE / "cpu.max").read_text(encoding="ascii").strip()
    memory_max = (CGROUP_SLICE / "memory.max").read_text(encoding="ascii").strip()
    if not cgroup_observation_allowed(f"{control_group}/fixture", cpu_max, memory_max):
        raise RuntimeError("worker cgroup path or configured CPU/memory ceiling is invalid")
    if cpu_max != "200000 100000" or memory_max != str(MAX_MEMORY_BYTES):
        raise RuntimeError("root worker slice does not expose the expected 200% CPU / 2 GiB limits")
    for pid in pids:
        if not pid_is_running(pid):
            raise RuntimeError("an observed worker or fake OpenCode process exited during cgroup validation")
        entries = Path(f"/proc/{pid}/cgroup").read_text(encoding="ascii").splitlines()
        unified = [line.split(":", 2)[2] for line in entries if line.startswith("0::")]
        if len(unified) != 1 or not unified[0].startswith(f"{CGROUP_PATH}/"):
            raise RuntimeError("process escaped the shared worker slice")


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


def test_cgroup_validator_negative_cases() -> None:
    """Exercise wrong-path and over-budget checks independently."""
    limit = str(MAX_MEMORY_BYTES)
    if cgroup_observation_allowed("/system.slice/jarvisworkers.slice/worker.service", "200000 100000", limit):
        raise RuntimeError("fixture accepted a worker in the wrong sibling path")
    if cgroup_observation_allowed(f"{CGROUP_PATH}/worker.service", "300000 100000", limit):
        raise RuntimeError("fixture accepted CPU above the shared budget")
    if cgroup_observation_allowed(f"{CGROUP_PATH}/worker.service", "200000 100000", str(MAX_MEMORY_BYTES + 1)):
        raise RuntimeError("fixture accepted memory above the shared budget")
    print("PASS: wrong-sibling path, CPU over-budget, and memory over-budget are rejected")


def make_fake_opencode(path: Path) -> None:
    path.write_text(
        """#!/usr/bin/env python3
import json, os, signal, subprocess, sys, time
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
    child_marker = root / "active" / (task_id + ".child")
    active.write_text(str(os.getpid()))
    child = subprocess.Popen(["/usr/bin/python3", "-c", "import time; time.sleep(120)"])
    child_marker.write_text(str(child.pid))
    def reap_child():
        if child.poll() is None:
            try:
                child.terminate()
            except ProcessLookupError:
                pass
        try:
            child.wait(timeout=3)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=3)
        child_marker.unlink(missing_ok=True)
    def stop(_signum, _frame):
        reap_child()
        active.unlink(missing_ok=True)
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, stop)
    print(json.dumps({"type":"step_start","sessionID":"fixture","part":{"type":"step-start"}}), flush=True)
    while not (root / "release" / task_id).exists():
        time.sleep(0.05)
    print(json.dumps({"type":"text","sessionID":"fixture","part":{"type":"text","text":"fixture-ok"}}), flush=True)
    print(json.dumps({"type":"step_finish","sessionID":"fixture","part":{"type":"step-finish","reason":"stop","cost":0.0,"tokens":{"input":0,"output":0}}}), flush=True)
    reap_child()
    active.unlink(missing_ok=True)
    raise SystemExit(0)
print(json.dumps({"error":"unsupported fixture invocation"}))
raise SystemExit(2)
""",
        encoding="utf-8",
    )
    compile(path.read_text(encoding="utf-8"), str(path), "exec")
    path.chmod(0o755)


def prepare_tasks(root: Path, fake: Path, ids: list[str]) -> None:
    tasks = root / "tasks"
    worktrees = root / "worktrees"
    tasks.mkdir(mode=0o770)
    worktrees.mkdir(mode=0o770)
    tasks.chmod(0o2770)
    worktrees.chmod(0o2770)
    source = root / "source"
    source.mkdir(mode=0o770)
    subprocess.run(["git", "init", "-q"], cwd=source, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "fixture@example.invalid"], cwd=source, check=True, capture_output=True
    )
    subprocess.run(["git", "config", "user.name", "Concurrency fixture"], cwd=source, check=True, capture_output=True)
    (source / "README.md").write_text("temporary fixture source\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=source, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-qm", "fixture source"], cwd=source, check=True, capture_output=True)
    for task_id in ids:
        task_dir = tasks / task_id
        task_dir.mkdir(mode=0o770)
        task_dir.chmod(0o2770)
        cwd = worktrees / task_id
        subprocess.run(
            ["git", "worktree", "add", "-q", "-b", f"fixture-{task_id}", str(cwd), "HEAD"],
            cwd=source,
            check=True,
            capture_output=True,
        )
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


def issue_reservation_requests(root: Path, ids: list[str], *, control_uid: int, worker_gid: int) -> None:
    for task_id in ids:
        spec = read_json(root / "tasks" / task_id / "launch.json")
        if spec.get("task_id") != task_id:
            raise RuntimeError("fixture task launch record is missing")
        # This fixture sizes fake, short-lived tasks only. Production retains
        # the 768 MiB reservation default; this value is not a RAM recommendation.
        request = make_reservation_request(
            task_id=task_id,
            run_id=spec["run_id"],
            reservation_bytes=256 * 1024 * 1024,
            ttl_seconds=30,
        )
        write_reservation_request(root, request)
        request_path = root / "tasks" / task_id / "reservation-request.json"
        os.chown(request_path, control_uid, worker_gid)
        request_info = request_path.stat()
        if request_info.st_uid != control_uid or request_info.st_gid != worker_gid or request_info.st_mode & 0o007:
            raise RuntimeError("reservation request did not receive the fixed control owner and worker group")


def prepare_service_accounts() -> tuple[int, int, int]:
    """Create the same distinct local identities as the installed unit fixture."""
    for user in (CONTROL_USER, WORKER_USER):
        try:
            pwd.getpwnam(user)
        except KeyError:
            continue
        raise RuntimeError("fixed acceptance user already exists; refusing account collision")
    try:
        grp.getgrnam(WORKER_GROUP)
    except KeyError:
        pass
    else:
        raise RuntimeError("fixed acceptance group already exists; refusing group collision")

    subprocess.run(["/usr/sbin/groupadd", "--system", WORKER_GROUP], check=True, capture_output=True)
    subprocess.run(["/usr/sbin/groupadd", "--system", CONTROL_USER], check=True, capture_output=True)
    subprocess.run(
        [
            "/usr/sbin/useradd",
            "--system",
            "--no-create-home",
            "--gid",
            CONTROL_USER,
            "--groups",
            WORKER_GROUP,
            "--shell",
            "/usr/sbin/nologin",
            CONTROL_USER,
        ],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            "/usr/sbin/useradd",
            "--system",
            "--no-create-home",
            "--gid",
            WORKER_GROUP,
            "--shell",
            "/usr/sbin/nologin",
            WORKER_USER,
        ],
        check=True,
        capture_output=True,
    )
    control_uid = pwd.getpwnam(CONTROL_USER).pw_uid
    worker_uid = pwd.getpwnam(WORKER_USER).pw_uid
    worker_gid = grp.getgrnam(WORKER_GROUP).gr_gid
    if control_uid == worker_uid or worker_gid not in os.getgrouplist(CONTROL_USER, pwd.getpwnam(CONTROL_USER).pw_gid):
        raise RuntimeError("acceptance did not create distinct control and worker identities")
    return control_uid, worker_uid, worker_gid


def test_scaffold_contract() -> None:
    """Run the imported #41 assertions with synthetic evidence, never as live RAM proof."""
    synthetic = SyntheticReserve(threshold_bytes=3, available_bytes=2)
    if synthetic.sufficient:
        raise RuntimeError("synthetic pressure fixture unexpectedly admitted another lane")
    if not SyntheticReserve(threshold_bytes=3, available_bytes=3).sufficient:
        raise RuntimeError("synthetic release fixture did not recover headroom")
    assert_queued_without_provider_spawn(
        AdmissionEvidence(
            task_state="queued",
            reservation_state="waiting",
            task_claimed=False,
            worker_started=False,
            provider_started=False,
        )
    )
    assert_stale_reservation_did_not_spawn(
        AdmissionEvidence(
            task_state="queued",
            reservation_state="revoked",
            task_claimed=False,
            worker_started=False,
            provider_started=False,
        )
    )


def main() -> int:
    require_disposable_runner()
    control_uid, worker_uid, worker_gid = prepare_service_accounts()
    token = uuid.uuid4().hex[:10]
    unit = f"jarvis-worker-acceptance-{token}.service"
    root = Path(tempfile.mkdtemp(prefix="jarvis-worker-acceptance-", dir="/tmp"))
    shutil.chown(root, user=WORKER_USER, group=WORKER_GROUP)
    root.chmod(0o2770)
    slice_created = False
    worker_started = False
    try:
        for name in ("active", "release"):
            (root / name).mkdir(mode=0o770)
            (root / name).chmod(0o2770)
        if root.stat().st_gid != worker_gid:
            raise RuntimeError("worker spool root does not inherit the fixed shared group")
        fake = root / "fake-opencode"
        make_fake_opencode(fake)
        runtime_root = root / "runtime"
        runtime_root.mkdir(mode=0o755)
        shutil.copytree(
            Path(__file__).resolve().parents[2] / "src" / "jarvis_core",
            runtime_root / "jarvis_core",
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        ids = ["accept-1", "accept-2", "accept-3", "accept-4"]
        prepare_tasks(root, fake, ids)
        test_scaffold_contract()
        test_cgroup_validator_negative_cases()

        fd = os.open(SLICE_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        slice_created = True
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(
                "[Unit]\nDescription=Disposable Jarvis worker acceptance slice\n\n[Slice]\nCPUQuota=200%\nMemoryMax=2G\nTasksMax=512\n"
            )
        command(["systemctl", "daemon-reload"])
        command(["systemctl", "start", SLICE_NAME])
        cgroup_path = command(["systemctl", "show", "--property=ControlGroup", "--value", SLICE_NAME])
        if cgroup_path != CGROUP_PATH:
            raise RuntimeError(f"systemd slice path mismatch: expected {CGROUP_PATH}, got {cgroup_path or 'empty'}")

        env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": str(root / "home"),
            "JARVIS_WORKER_ROOT": str(root),
            "PYTHONPATH": str(runtime_root),
            "JARVIS_AGENT_MAX_CONCURRENCY": "3",
            "JARVIS_WORKER_POLL_SECONDS": "0.05",
            "JARVIS_WORKER_HEARTBEAT_SECONDS": "1",
            "JARVIS_WORKER_CANCEL_GRACE_SECONDS": "10",
            "JARVIS_WORKER_CPU_LIMIT": "2",
            "JARVIS_WORKER_MEMORY_LIMIT_MB": "2048",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        if os.environ.get("LD_LIBRARY_PATH"):
            env["LD_LIBRARY_PATH"] = os.environ["LD_LIBRARY_PATH"]
        Path(env["HOME"]).mkdir(mode=0o700)
        shutil.chown(env["HOME"], user=WORKER_USER, group=WORKER_GROUP)
        args = [
            "systemd-run",
            "--quiet",
            "--collect",
            f"--unit={unit.removesuffix('.service')}",
            f"--slice={SLICE_NAME}",
            "--property=Type=simple",
            f"--property=User={WORKER_USER}",
            f"--property=Group={WORKER_GROUP}",
            f"--property=SupplementaryGroups={WORKER_GROUP}",
            "--property=KillMode=control-group",
            "--property=Restart=no",
            "--property=TimeoutStopSec=40s",
        ]
        args.extend(f"--setenv={key}={value}" for key, value in env.items())
        args.extend([sys.executable, "-m", "jarvis_core.cli", "agent-worker", "--worker-root", str(root)])
        if command(["systemctl", "show", "--property=LoadState", "--value", unit], check=False) == "loaded":
            raise RuntimeError("randomized worker unit name collision; refusing to stop an existing unit")
        worker_started = True
        command(args)
        control_group = command(["systemctl", "show", "--property=ControlGroup", "--value", unit])
        wait_for(
            lambda: read_json(root / "worker-identity.json").get("max_concurrency") == 3,
            "worker identity to become ready",
            timeout=15,
        )
        if (
            Path(f"/proc/{int(command(['systemctl', 'show', '--property=MainPID', '--value', unit]))}").stat().st_uid
            != worker_uid
        ):
            raise RuntimeError("worker service did not run under the fixed executor account")
        issue_reservation_requests(root, ids, control_uid=control_uid, worker_gid=worker_gid)

        active_dir = root / "active"

        def parent_markers() -> list[Path]:
            return [path for path in active_dir.iterdir() if not path.name.endswith(".child")]

        try:
            wait_for(
                lambda: len(parent_markers()) == 3
                and all((active_dir / f"{task_id}.child").is_file() for task_id in ids[:3])
                and all((root / "tasks" / task_id / "claimed").exists() for task_id in ids[:3])
                and all((root / "tasks" / task_id / "started.json").exists() for task_id in ids[:3]),
                "three live tasks",
            )
        except RuntimeError:

            def record(path: Path, fields: tuple[str, ...] = ()) -> dict:
                try:
                    value = read_json(path)
                    return {"present": True, "uid": path.stat().st_uid, **{key: value.get(key) for key in fields}}
                except OSError:
                    return {"present": False}

            unit_state = command(
                ["systemctl", "show", "--property=ActiveState,SubState,MainPID", "--value", unit],
                check=False,
            )
            per_task = {}
            for task_id in ids[:3]:
                task_dir = root / "tasks" / task_id
                request = read_reservation_request(root, task_id, allowed_uids={control_uid})
                ack = read_reservation_ack(root, request, allowed_uids={worker_uid}) if request else None
                per_task[task_id] = {
                    "request": record(
                        task_dir / "reservation-request.json",
                        ("state", "created_at", "expires_at"),
                    ),
                    "ack": record(
                        task_dir / "reservation-ack.json",
                        ("state", "reason", "memory_current_bytes", "memory_max_bytes"),
                    ),
                    "request_valid_for_control_uid": request is not None,
                    "ack_valid_for_worker_uid": ack is not None,
                    "claimed": (task_dir / "claimed").exists(),
                    "started": record(task_dir / "started.json", ("pid",)),
                    "status": record(task_dir / "status.json", ("state", "stop_reason")),
                    "active_marker": (active_dir / task_id).is_file(),
                }
            print(
                json.dumps(
                    {
                        "acceptance_diagnostic": "live_tasks_timeout",
                        "worker_unit": unit_state,
                        "worker_uid": worker_uid,
                        "control_uid": control_uid,
                        "worker_identity": record(
                            root / "worker-identity.json", ("pid", "max_concurrency", "heartbeat_at")
                        ),
                        "tasks": per_task,
                    },
                    sort_keys=True,
                ),
                flush=True,
            )
            raise
        request_owners = {(root / "tasks" / task_id / "reservation-request.json").stat().st_uid for task_id in ids[:3]}
        if request_owners != {control_uid}:
            raise RuntimeError("reservation requests were not written by the fixed control account")
        if (active_dir / ids[3]).exists() or (active_dir / f"{ids[3]}.child").exists():
            raise RuntimeError("fourth task started before a lane was released")
        fourth = root / "tasks" / ids[3]
        if (fourth / "claimed").exists() or (fourth / "started.json").exists():
            raise RuntimeError("fourth task was claimed before a lane was released")
        fourth_request = read_reservation_request(root, ids[3], allowed_uids={control_uid})
        fourth_ack = (
            read_reservation_ack(root, fourth_request, allowed_uids={worker_uid})
            if fourth_request is not None
            else None
        )
        fourth_evidence = evidence_from_markers(
            task_state="queued",
            reservation_state=fourth_ack["state"] if fourth_ack is not None else "waiting",
            task_id=ids[3],
            task_dir=fourth,
            active_dir=active_dir,
        )
        assert_queued_without_provider_spawn(fourth_evidence)
        worker_pid = int(command(["systemctl", "show", "--property=MainPID", "--value", unit]))
        if Path(f"/proc/{worker_pid}").stat().st_uid != worker_uid:
            raise RuntimeError("worker service did not run under the fixed executor account")
        # Directory iteration order is not task order. Pair each OpenCode PID
        # with its own descendant marker so cancellation checks cannot mistake
        # a still-running neighbor for the cancelled task (or vice versa).
        task_pids = {task_id: int((active_dir / task_id).read_text(encoding="ascii")) for task_id in ids[:3]}
        descendant_pids = {
            task_id: int((active_dir / f"{task_id}.child").read_text(encoding="ascii")) for task_id in ids[:3]
        }
        cancelled_tree = {task_pids[ids[0]], descendant_pids[ids[0]]}
        check_limits(control_group, [worker_pid, *task_pids.values(), *descendant_pids.values()])

        # Free exactly one occupied slot through normal task cancellation.
        (root / "tasks" / ids[0] / "cancel").write_text("cancelled\n", encoding="ascii")
        wait_for(
            lambda: read_json(root / "tasks" / ids[0] / "status.json").get("state") == "cancelled",
            "one task cancellation",
        )
        try:
            wait_for(
                lambda: not any(pid_is_running(pid) for pid in cancelled_tree),
                "cancelled process tree to exit",
            )
        except RuntimeError as exc:
            states = ",".join(f"{pid}={process_state(pid)}" for pid in sorted(cancelled_tree))
            raise RuntimeError(f"cancelled process tree remains ({states})") from exc
        wait_for(lambda: (root / "active" / ids[3]).is_file(), "fourth task to enter the released slot")
        if not (fourth / "claimed").exists() or not (fourth / "started.json").exists():
            raise RuntimeError("fourth task entered a lane without a worker claim and start record")
        wait_for(lambda: (active_dir / f"{ids[3]}.child").is_file(), "fourth task descendant to start")
        task_pids[ids[3]] = int((active_dir / ids[3]).read_text(encoding="ascii"))
        descendant_pids[ids[3]] = int((active_dir / f"{ids[3]}.child").read_text(encoding="ascii"))
        survivors = [ids[1], ids[2], ids[3]]
        if not all((active_dir / task_id).is_file() for task_id in survivors):
            raise RuntimeError("cancelling one task stopped a neighboring task")
        survivor_pids = [task_pids[task_id] for task_id in survivors]
        survivor_children = [descendant_pids[task_id] for task_id in survivors]
        if not all(pid_is_running(pid) for pid in [*survivor_pids, *survivor_children]):
            raise RuntimeError("a neighboring fake OpenCode process exited during cancellation")
        check_limits(control_group, [worker_pid, *survivor_pids, *survivor_children])

        for task_id in survivors:
            (root / "release" / task_id).touch()
        wait_for(
            lambda: all(
                read_json(root / "tasks" / task_id / "status.json").get("state") == "completed" for task_id in survivors
            ),
            "all remaining tasks to complete",
        )
        wait_for(lambda: not list(active_dir.iterdir()), "all fake process markers to be reaped")
        print("PASS: fixed control UID wrote reservations and fixed executor UID admitted three lanes")
        print("PASS: 3 fake OpenCode processes and their descendants ran under one root-slice limit")
        print("PASS: fourth task was unclaimed until release; cancelling one lane left peer processes alive")
        print("PASS: current reservation ACKs admitted the first three; #41 pressure/stale assertions passed")
        print("NOTE: 256 MiB reservation is fixture-only for tiny fake processes; production default remains 768 MiB")
        print("NOTE: memory.max confirms the configured ceiling, not available RAM or headroom")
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
        raise SystemExit(1) from None
