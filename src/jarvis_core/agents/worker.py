"""Executor worker: runs under a separate UID with no access to control state."""

from __future__ import annotations

import fcntl
import json
import logging
import os
import pwd
import signal
import subprocess
import time
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .opencode import OpenCodeAdapter, parse_jsonl_stdout, read_session_id
from .quota import snapshot_from_limits
from .resources import ProcessTracker, ResourceGovernor
from .util import child_environment, disk_usage, read_tail, secure_read_text
from .worker_admission import (
    MAX_CAPACITY,
    check_system_worker_cgroup,
    read_capacity_lease_details,
    write_worker_state,
)
from .worker_protocol import (
    WorkerProtocolError,
    atomic_write_json,
    read_json,
    validate_spec_paths,
    write_cancel,
    write_text_atomic,
)

logger = logging.getLogger(__name__)
WORKER_SYSTEMD_STOP_TIMEOUT_SECONDS = 30
WORKER_STOP_CLEANUP_MARGIN_SECONDS = 10


@dataclass(frozen=True)
class UsageLimitsObservation:
    measured_at: str
    status: str
    data: dict[str, Any] | None


@dataclass
class WorkerConfig:
    worker_root: Path
    home: str
    heartbeat_seconds: int = 5
    cancel_grace_seconds: int = 10
    poll_seconds: float = 0.5
    log_tail_bytes: int = 32 * 1024
    session_export_timeout_seconds: int = 20
    cpu_limit: int = 2
    memory_limit_mb: int = 2048
    max_concurrency: int = MAX_CAPACITY
    control_uid: int | None = None

    def __post_init__(self) -> None:
        if not 1 <= self.max_concurrency <= MAX_CAPACITY:
            raise ValueError(f"worker max_concurrency must be between 1 and {MAX_CAPACITY}")

    @classmethod
    def from_env(cls) -> WorkerConfig:
        raw = os.environ.get("JARVIS_WORKER_ROOT")
        if not raw:
            raise ValueError("JARVIS_WORKER_ROOT is required for agent-worker")
        max_concurrency = int(os.environ.get("JARVIS_WORKER_MAX_CONCURRENCY", MAX_CAPACITY))
        if not 1 <= max_concurrency <= MAX_CAPACITY:
            raise ValueError(f"JARVIS_WORKER_MAX_CONCURRENCY must be between 1 and {MAX_CAPACITY}")
        raw_control_uid = os.environ.get("JARVIS_CONTROL_UID")
        if raw_control_uid is not None:
            control_uid = int(raw_control_uid)
        else:
            try:
                control_uid = pwd.getpwnam("jarvis-core").pw_uid
            except KeyError:
                control_uid = None
        return cls(
            worker_root=Path(raw).expanduser().resolve(),
            home=os.environ.get("HOME", str(Path(raw) / "home")),
            heartbeat_seconds=int(os.environ.get("JARVIS_WORKER_HEARTBEAT_SECONDS", 5)),
            cancel_grace_seconds=int(os.environ.get("JARVIS_WORKER_CANCEL_GRACE_SECONDS", 10)),
            poll_seconds=float(os.environ.get("JARVIS_WORKER_POLL_SECONDS", 0.5)),
            log_tail_bytes=int(os.environ.get("JARVIS_WORKER_LOG_TAIL_BYTES", 32 * 1024)),
            session_export_timeout_seconds=int(os.environ.get("JARVIS_WORKER_SESSION_EXPORT_TIMEOUT_SECONDS", 20)),
            cpu_limit=int(os.environ.get("JARVIS_WORKER_CPU_LIMIT", 2)),
            memory_limit_mb=int(os.environ.get("JARVIS_WORKER_MEMORY_LIMIT_MB", 2048)),
            max_concurrency=max_concurrency,
            control_uid=control_uid,
        )


class AgentWorker:
    def __init__(self, config: WorkerConfig) -> None:
        self.config = config
        self.worker_root = config.worker_root
        self.tasks_root = self.worker_root / "tasks"
        self._stop = False
        self._stop_requested_at: float | None = None
        self._shutdown_cancellation_sent = False
        self._lock_handle = None
        self._governor = ResourceGovernor(
            cpu_limit=config.cpu_limit,
            memory_limit_mb=config.memory_limit_mb,
        )

    def run(self) -> int:
        self.tasks_root.mkdir(mode=0o2770, parents=True, exist_ok=True)
        if not self._acquire_lock():
            logger.error("Another agent worker holds the lock")
            return 1
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, self._on_signal)
        logger.info("Agent worker started under UID %s", os.getuid())
        active: dict[Future[bool], str] = {}
        executor = ThreadPoolExecutor(max_workers=self.config.max_concurrency, thread_name_prefix="jarvis-worker")
        try:
            while True:
                for future, task_id in list(active.items()):
                    if future.done():
                        active.pop(future)
                        try:
                            future.result()
                        except Exception:  # noqa: BLE001 - one bad task must not stop the worker
                            logger.exception("Agent worker task failed: %s", task_id)

                if self._stop and not active:
                    break
                if self._stop and active and not self._shutdown_cancellation_sent:
                    grace_budget = self.config.cancel_grace_seconds + WORKER_STOP_CLEANUP_MARGIN_SECONDS
                    drain_seconds = max(0, WORKER_SYSTEMD_STOP_TIMEOUT_SECONDS - grace_budget)
                    if (
                        self._stop_requested_at is not None
                        and time.monotonic() - self._stop_requested_at >= drain_seconds
                    ):
                        for task_id in set(active.values()):
                            with suppress(OSError):
                                write_cancel(self.worker_root, self.tasks_root / task_id, "worker_shutdown")
                        self._shutdown_cancellation_sent = True
                requested_capacity, lease_reason = (
                    (1, "single_slot")
                    if self._stop
                    else read_capacity_lease_details(
                        self.worker_root,
                        maximum=self.config.max_concurrency,
                        allowed_uids={self.config.control_uid if self.config.control_uid is not None else os.getuid()},
                    )
                )
                capacity_reason = lease_reason
                if requested_capacity > 1:
                    gate = check_system_worker_cgroup()
                    if gate.allowed:
                        capacity = requested_capacity
                        capacity_reason = gate.reason
                    else:
                        capacity = 1
                        capacity_reason = gate.reason
                else:
                    capacity = 1
                available = max(0, capacity - len(active))
                queued: list[str] = []
                tasks = sorted(self.tasks_root.iterdir()) if self.tasks_root.exists() else []
                for directory in tasks:
                    if self._stop:
                        break
                    if not directory.is_dir():
                        continue
                    spec_path = directory / "launch.json"
                    if not spec_path.is_file() or (directory / "status.json").exists():
                        continue
                    if directory.name in active.values():
                        continue
                    queued.append(directory.name)
                    if available:
                        active[executor.submit(self._run_spec, spec_path, directory)] = directory.name
                        available -= 1
                        queued.pop()
                self._publish_admission_state(
                    capacity,
                    active.values(),
                    queued,
                    phase="draining" if self._stop else "running",
                    capacity_reason=capacity_reason,
                )
                time.sleep(self.config.poll_seconds)
        finally:
            executor.shutdown(wait=True, cancel_futures=False)
            self._publish_admission_state(1, (), (), phase="stopped")
            self._release_lock()
            logger.info("Agent worker stopped")
        return 0

    def _publish_admission_state(
        self, capacity: int, active, queued, *, phase: str, capacity_reason: str = "single_slot"
    ) -> None:
        write_worker_state(
            self.worker_root,
            {
                "phase": phase,
                "heartbeat_at": _now(),
                "capacity": capacity,
                "capacity_reason": capacity_reason,
                "active_count": len(active),
                "active_task_ids": sorted(active),
                "queued_count": len(queued),
                "queued_task_ids": sorted(queued),
            },
        )

    def _on_signal(self, _signum, _frame) -> None:
        if not self._stop:
            self._stop_requested_at = time.monotonic()
        self._stop = True

    def _acquire_lock(self) -> bool:
        path = self.worker_root / "worker.lock"
        handle = open(path, "a+", encoding="ascii")  # noqa: SIM115 - process lifetime
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return False
        handle.seek(0)
        handle.truncate()
        handle.write(str(os.getpid()))
        handle.flush()
        self._lock_handle = handle
        return True

    def _release_lock(self) -> None:
        if self._lock_handle is not None:
            try:
                fcntl.flock(self._lock_handle.fileno(), fcntl.LOCK_UN)
            finally:
                self._lock_handle.close()
                self._lock_handle = None

    def _run_spec(self, spec_path: Path, directory: Path) -> bool:
        claimed = directory / "claimed"
        try:
            fd = os.open(claimed, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o660)
            os.close(fd)
        except FileExistsError:
            status_path = directory / "status.json"
            if not status_path.exists():
                self._write_status(
                    directory,
                    {
                        "state": "interrupted",
                        "stop_reason": "worker_restart",
                        "exit_code": None,
                        "started_at": None,
                        "finished_at": _now(),
                        "duration_ms": None,
                        "active_seconds": None,
                        "session_id": None,
                        "summary": "worker restarted after claim without a final status",
                        "usage": {},
                        "resource_usage": {},
                        "error": "worker_restart",
                    },
                )
                return True
            return False
        spec = read_json(spec_path, root=self.worker_root, allowed_uids=None, max_bytes=256 * 1024)
        if spec is None:
            self._write_status(directory, {"state": "failed", "stop_reason": "invalid_spec", "exit_code": None})
            return True
        try:
            validate_spec_paths(spec, self.worker_root)
        except WorkerProtocolError as exc:
            self._write_status(directory, {"state": "failed", "stop_reason": "invalid_spec", "error": str(exc)})
            return True
        return self._execute(spec, directory)

    def _execute(self, spec: dict[str, Any], directory: Path) -> bool:
        started_at: str | None = None
        started_path = Path(spec["started_path"])
        status_path = Path(spec["status_path"])
        cancel_path = Path(spec["cancel_path"])
        heartbeat_path = Path(spec["heartbeat_path"])
        stdout_path = Path(spec["stdout_path"])
        stderr_path = Path(spec["stderr_path"])
        session_export_path = Path(spec["session_export_path"])
        workdir = Path(spec["cwd"])
        timeout_seconds = int(spec["timeout_seconds"])
        process: subprocess.Popen[bytes] | None = None
        stdout_handle = None
        stderr_handle = None
        tracker: ProcessTracker | None = None
        reason = "unknown"
        active_started = time.monotonic()
        session_id: str | None = None
        provider = spec.get("provider")
        subscription = spec.get("subscription")
        quota_before = snapshot_from_limits(
            None,
            provider=provider,
            subscription=subscription,
            measured_at=None,
            status="not_measured",
        )
        quota_after = snapshot_from_limits(
            None,
            provider=provider,
            subscription=subscription,
            measured_at=None,
            status="not_measured",
        )
        try:
            for path in (stdout_path, stderr_path):
                path.touch(mode=0o660, exist_ok=True)
            stdout_handle = open(stdout_path, "wb")  # noqa: SIM115 - closed in finally
            stderr_handle = open(stderr_path, "wb")  # noqa: SIM115 - closed in finally
            env = self._task_child_environment(workdir, directory / "tmp")
            env["GIT_TERMINAL_PROMPT"] = "0"
            os.makedirs(directory / "tmp", mode=0o700, exist_ok=True)
            limits_before_observation = self._usage_limits(spec["argv"][0], workdir, directory)
            limits_before = limits_before_observation.data
            quota_before = snapshot_from_limits(
                limits_before,
                provider=provider,
                subscription=subscription,
                measured_at=limits_before_observation.measured_at,
                status=limits_before_observation.status,
            )
            process = subprocess.Popen(
                spec["argv"],
                cwd=str(workdir),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=stdout_handle,
                stderr=stderr_handle,
                start_new_session=True,
                close_fds=True,
            )
            # Only a successfully spawned provider process counts as started.
            # In particular, a launch OSError must not produce task.started.
            started_at = _now()
            pgid = process.pid
            with suppress(OSError):
                pgid = os.getpgid(process.pid)
            self._governor.apply_affinity(process.pid)
            atomic_write_json(
                started_path,
                {
                    "pid": process.pid,
                    "pgid": pgid,
                    "started_at": started_at,
                    "heartbeat_at": _now(),
                    "session_id": None,
                    "quota_before": quota_before,
                },
                root=self.worker_root,
            )
            tracker = ProcessTracker(process.pid)
            tracker.observe()
            deadline = active_started + timeout_seconds
            last_heartbeat = 0.0
            last_metrics = 0.0
            last_session = ""
            while True:
                cancel_reason = _read_cancel(self.worker_root, cancel_path)
                if cancel_reason:
                    reason = cancel_reason
                    break
                if time.monotonic() >= deadline:
                    reason = "timeout"
                    break
                if process.poll() is not None:
                    reason = "exit"
                    break
                sample = tracker.observe()
                if self._governor.memory_exceeded(sample):
                    reason = "memory_limit"
                    break
                now = time.monotonic()
                if now - last_heartbeat >= self.config.heartbeat_seconds:
                    write_text_atomic(heartbeat_path, _now() + "\n", root=self.worker_root, mode=0o660)
                    last_heartbeat = now
                session = read_session_id(stdout_path)
                if session and session != last_session:
                    session_id = session
                    last_session = session_id
                    atomic_write_json(
                        started_path,
                        {
                            "pid": process.pid,
                            "pgid": pgid,
                            "started_at": started_at,
                            "heartbeat_at": _now(),
                            "session_id": session_id,
                            "quota_before": quota_before,
                        },
                        root=self.worker_root,
                    )
                if now - last_metrics >= 2:
                    snapshot = tracker.metrics(active_seconds=now - active_started)
                    atomic_write_json(
                        status_path.with_name("progress.json"),
                        {"resource_usage": snapshot, "updated_at": _now()},
                        root=self.worker_root,
                    )
                    last_metrics = now
                time.sleep(min(self.config.poll_seconds, 0.5))

            if process.poll() is None:
                self._terminate(process, pgid)
            else:
                self._governor.terminate_group(pgid, signal.SIGKILL)
            exit_code = process.returncode
            parsed = parse_jsonl_stdout(stdout_path)
            session_id = parsed.session_id or session_id
            summary = parsed.summary or read_tail(stdout_path, self.config.log_tail_bytes)
            if reason in {"cancelled", "worker_shutdown", "timeout", "memory_limit"}:
                status = {
                    "cancelled": "cancelled",
                    "worker_shutdown": "interrupted",
                    "timeout": "failed",
                    "memory_limit": "failed",
                }[reason]
                stop_reason = reason
            elif exit_code == 0:
                status, stop_reason = "completed", "exit_0"
            else:
                status, stop_reason = "failed", "exit_nonzero"

            export_ok = False
            if session_id and status in {"completed", "failed"}:
                export_ok = self._export_session(spec["argv"][0], session_id, workdir, session_export_path, directory)
            export_info = None
            if export_ok:
                export_info = OpenCodeAdapter.session_export_info(session_export_path)
            limits_after_observation = self._usage_limits(spec["argv"][0], workdir, directory)
            limits_after = limits_after_observation.data
            quota_after = snapshot_from_limits(
                limits_after,
                provider=provider,
                subscription=subscription,
                measured_at=limits_after_observation.measured_at,
                status=limits_after_observation.status,
            )
            usage = {
                "input_tokens": parsed.input_tokens,
                "output_tokens": parsed.output_tokens,
                "cache_read_tokens": parsed.cache_read_tokens,
                "cache_write_tokens": parsed.cache_write_tokens,
                "reasoning_tokens": parsed.reasoning_tokens,
                "requests": parsed.requests,
                "steps": parsed.steps,
                "cost_usd": parsed.cost_usd,
            }
            actual_model = None
            actual_reasoning = None
            if export_info:
                for key in (
                    "input_tokens",
                    "output_tokens",
                    "cache_read_tokens",
                    "cache_write_tokens",
                    "reasoning_tokens",
                    "cost_usd",
                ):
                    if export_info.get(key) is not None:
                        usage[key] = export_info[key]
                actual_model = export_info.get("actual_model")
                actual_reasoning = export_info.get("actual_variant")
                session_id = export_info.get("session_id") or session_id
            finished_at = _now()
            active_seconds = time.monotonic() - active_started
            resources = tracker.metrics(active_seconds=active_seconds) if tracker else {}
            resources["disk_bytes"] = disk_usage(workdir)
            status_payload = {
                "state": status,
                "stop_reason": stop_reason,
                "exit_code": exit_code,
                "started_at": started_at,
                "finished_at": finished_at,
                "duration_ms": int(active_seconds * 1000),
                "active_seconds": round(active_seconds, 3),
                "session_id": session_id,
                "summary": summary[: self.config.log_tail_bytes],
                "usage": usage,
                "resource_usage": resources,
                "provider_stop_reason": parsed.provider_stop_reason,
                "actual_model": actual_model,
                "actual_reasoning": actual_reasoning,
                "limits_before": limits_before,
                "limits_after": limits_after,
                "quota_before": quota_before,
                "quota_after": quota_after,
                "session_export_path": str(session_export_path) if export_ok else None,
                "error": parsed.errors[0] if parsed.errors else None,
                "worker_pid": os.getpid(),
                "child_pid": process.pid,
                "child_pgid": pgid,
            }
            self._write_status(directory, status_payload)
        except Exception as exc:  # noqa: BLE001 - worker must persist a final status
            if process is not None and process.poll() is None:
                self._terminate(process, process.pid)
            self._write_status(
                directory,
                {
                    "state": "failed",
                    "stop_reason": "worker_error",
                    "exit_code": None,
                    "started_at": started_at,
                    "finished_at": _now(),
                    "quota_before": quota_before,
                    "quota_after": quota_after,
                    "error": str(exc)[:1000],
                },
            )
            logger.exception("Agent worker failed for %s", spec.get("task_id"))
        finally:
            if stdout_handle is not None:
                stdout_handle.close()
            if stderr_handle is not None:
                stderr_handle.close()
        return True

    def _task_child_environment(self, workdir: Path, tmpdir: Path) -> dict[str, str]:
        """Trust only this validated task worktree for Git subprocesses."""

        root = self.worker_root.resolve()
        workdir = workdir.resolve()
        if not workdir.is_relative_to(root):
            raise WorkerProtocolError("work directory escapes the worker root")
        env = child_environment(home=self.config.home, tmpdir=str(tmpdir))
        env["GIT_CONFIG_COUNT"] = "1"
        env["GIT_CONFIG_KEY_0"] = "safe.directory"
        env["GIT_CONFIG_VALUE_0"] = str(workdir)
        return env

    def _terminate(self, process: subprocess.Popen[bytes], pgid: int) -> None:
        if process.poll() is None:
            self._governor.terminate_group(pgid, signal.SIGTERM)
            try:
                process.wait(timeout=self.config.cancel_grace_seconds)
            except subprocess.TimeoutExpired:
                self._governor.terminate_group(pgid, signal.SIGKILL)
                with suppress(subprocess.TimeoutExpired):
                    process.wait(timeout=5)
        self._governor.terminate_group(pgid, signal.SIGKILL)

    def _usage_limits(self, binary: str, workdir: Path, task_dir: Path) -> UsageLimitsObservation:
        # Verified against OpenCode 2.4.4. The raw response is preserved in
        # ``limits_before``/``limits_after`` metrics; events receive only the
        # normalized, sanitized snapshot from ``quota``.
        measured_at = _now()
        try:
            result = subprocess.run(
                [binary, "api", "--standalone", "GET", "/api/experimental/usage/limits"],
                cwd=str(workdir),
                env=self._task_child_environment(workdir, task_dir / "tmp"),
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return UsageLimitsObservation(_now(), "timeout", None)
        except OSError:
            return UsageLimitsObservation(_now(), "unavailable", None)
        measured_at = _now()
        if result.returncode != 0:
            return UsageLimitsObservation(measured_at, "unavailable", None)
        try:
            payload = json.loads(result.stdout)
        except ValueError:
            return UsageLimitsObservation(measured_at, "invalid_response", None)
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            return UsageLimitsObservation(measured_at, "invalid_response", None)
        return UsageLimitsObservation(measured_at, "observed", data)

    def _export_session(self, binary: str, session_id: str, workdir: Path, output: Path, task_dir: Path) -> bool:
        try:
            result = subprocess.run(
                [binary, "session", "export", session_id, "--sanitize"],
                cwd=str(workdir),
                env=self._task_child_environment(workdir, task_dir / "tmp"),
                capture_output=True,
                timeout=self.config.session_export_timeout_seconds,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return False
        if result.returncode != 0:
            return False
        output.write_bytes(result.stdout)
        with suppress(OSError):
            os.chmod(output, 0o660)
        return True

    def _write_status(self, directory: Path, payload: dict[str, Any]) -> None:
        atomic_write_json(directory / "status.json", payload, root=self.worker_root, mode=0o660)


def _read_cancel(root: Path, path: Path) -> str | None:
    text = secure_read_text(root, path, allowed_uids=None, max_bytes=4096)
    if text is None:
        return None
    text = text.strip()
    if not text:
        return None
    return text if text in {"cancelled", "timeout", "memory_limit", "worker_shutdown"} else "cancelled"


def _now() -> str:
    from ..timeutil import isoformat, utcnow

    return isoformat(utcnow())


def run_worker(config: WorkerConfig) -> int:
    return AgentWorker(config).run()
