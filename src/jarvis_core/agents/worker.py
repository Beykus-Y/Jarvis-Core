"""Executor worker: runs under a separate UID with no access to control state."""

from __future__ import annotations

import fcntl
import json
import logging
import os
import pwd
import queue
import secrets
import signal
import subprocess
import threading
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import antigravity, antigravity_containment, antigravity_evidence
from .opencode import OpenCodeAdapter, parse_jsonl_stdout, read_session_id
from .quota import snapshot_from_limits
from .resources import ProcessTracker, ResourceGovernor, sample_process_tree
from .util import child_environment, disk_usage, read_tail, secure_read_text
from .worker_memory import WorkerMemoryUnavailable, decide_additional_lanes, read_worker_slice_memory
from .worker_process_readiness import SNAPSHOT, idle_process_evidence
from .worker_protocol import (
    WorkerProtocolError,
    atomic_write_json,
    read_json,
    validate_spec_paths,
    write_text_atomic,
)
from .worker_reservation import (
    DEFAULT_PRESSURE_MARGIN_BYTES,
    DEFAULT_RESERVATION_BYTES,
    read_reservation_ack,
    read_reservation_request,
    reservation_guard,
    reservation_required,
    verify_reservation,
    write_reservation_ack,
)
from .worker_usage import (
    WORKER_USAGE_FILENAME,
    capture_worker_usage_snapshot,
    unknown_worker_usage_snapshot,
)

logger = logging.getLogger(__name__)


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
    max_concurrency: int = 1
    antigravity_binary: str | None = None
    antigravity_home: Path | None = None
    antigravity_require_trusted_worktree: bool = False
    antigravity_pool_enabled: bool = False
    reservation_bytes: int = DEFAULT_RESERVATION_BYTES
    memory_safety_margin_bytes: int = DEFAULT_PRESSURE_MARGIN_BYTES
    # Internal fixture injection only. Production reads the fixed control
    # service account from the system account database; this is never env-fed.
    reservation_control_uid: int | None = None

    def __post_init__(self) -> None:
        if not 1 <= self.max_concurrency <= 3:
            raise ValueError("agent_max_concurrency must be between 1 and 3")
        if self.antigravity_pool_enabled and self.max_concurrency != 1:
            raise ValueError("Antigravity pool requires exactly one local worker lane")
        if not 0 <= self.cancel_grace_seconds <= 20:
            raise ValueError("worker cancel grace must be between 0 and 20 seconds")
        if self.reservation_control_uid is not None and (
            type(self.reservation_control_uid) is not int or self.reservation_control_uid < 0
        ):
            raise ValueError("reservation control UID must be a non-negative integer")

    @classmethod
    def from_env(cls) -> WorkerConfig:
        raw = os.environ.get("JARVIS_WORKER_ROOT")
        if not raw:
            raise ValueError("JARVIS_WORKER_ROOT is required for agent-worker")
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
            max_concurrency=int(os.environ.get("JARVIS_AGENT_MAX_CONCURRENCY", 1)),
            antigravity_binary=os.environ.get("JARVIS_AGY_BIN") or None,
            antigravity_home=Path(os.environ["JARVIS_AGY_HOME"]) if os.environ.get("JARVIS_AGY_HOME") else None,
            antigravity_require_trusted_worktree=os.environ.get("JARVIS_AGY_REQUIRE_TRUSTED_WORKTREE") == "1",
            antigravity_pool_enabled=os.environ.get("JARVIS_AGY_POOL_SIZE", "0") in ("2", "3"),
        )


class AgentWorker:
    def __init__(self, config: WorkerConfig) -> None:
        self.config = config
        self.worker_root = config.worker_root
        self.tasks_root = self.worker_root / "tasks"
        self._stop = threading.Event()
        self._lock_handle = None
        self._inflight: set[Path] = set()
        self._inflight_lock = threading.Lock()
        self._lane_changed = threading.Event()
        # The coordinator bounds queued+running items with _inflight before enqueueing.
        self._lane_queue: queue.Queue[tuple[Path, Path] | None] = queue.Queue()
        self._active_processes: dict[str, int] = {}
        self._active_processes_lock = threading.Lock()
        self._reservation_lock = threading.RLock()
        self._worker_epoch = "epoch_" + secrets.token_urlsafe(32)
        self._active_reservations: dict[str, tuple[int, int]] = {}
        self._identity_updated = 0.0
        self._identity_attempted = 0.0
        self._control_uid: int | None = None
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
        lanes = [
            threading.Thread(target=self._run_lane, name=f"jarvis-worker-lane-{index + 1}", daemon=True)
            for index in range(self.config.max_concurrency)
        ]
        try:
            if reservation_required(self.config.max_concurrency):
                self._control_uid = self._reservation_control_uid()
                self._write_worker_identity()
            else:
                # A single-slot worker has no reservation handshake, but its
                # independently observed identity is still needed for readiness.
                # Keep legacy execution available when the optional heartbeat
                # file cannot be published; readiness then remains unknown.
                self._refresh_worker_identity(best_effort=True)
            for lane in lanes:
                lane.start()
            while not self._stop.is_set():
                if reservation_required(self.config.max_concurrency):
                    self._refresh_worker_identity()
                    self._service_reservations()
                else:
                    self._refresh_worker_identity(best_effort=True)
                tasks = sorted(self.tasks_root.iterdir()) if self.tasks_root.exists() else []
                worked = False
                for directory in tasks:
                    if self._stop.is_set():
                        break
                    if not directory.is_dir():
                        continue
                    spec_path = directory / "launch.json"
                    if not spec_path.exists():
                        continue
                    if (directory / "status.json").exists():
                        continue
                    with self._inflight_lock:
                        if directory in self._inflight:
                            continue
                        claim_exists = (directory / "claimed").exists()
                        capacity_available = len(self._inflight) < self.config.max_concurrency
                        if capacity_available and not claim_exists:
                            self._inflight.add(directory)
                    if claim_exists:
                        # A claim not owned by this coordinator is from an earlier worker
                        # process. Reap it only after the active-lane check above.
                        self._reap_claimed(directory)
                        worked = True
                    elif capacity_available:
                        if reservation_required(self.config.max_concurrency) and not self._reservation_is_current(
                            directory
                        ):
                            with self._inflight_lock:
                                self._inflight.discard(directory)
                            continue
                        self._lane_queue.put_nowait((spec_path, directory))
                        worked = True
                if not worked:
                    self._lane_changed.wait(self.config.poll_seconds)
                    self._lane_changed.clear()
        finally:
            self._stop.set()
            # Queued specs are claimed and finalized as interrupted before the worker
            # releases its lock, so a restart cannot launch a stale request.
            for _ in lanes:
                self._lane_queue.put(None)
            join_timeout = 25.0
            deadline = time.monotonic() + join_timeout
            for lane in lanes:
                lane.join(timeout=max(0.0, deadline - time.monotonic()))
            alive = [lane for lane in lanes if lane.is_alive()]
            if alive:
                logger.error("Worker lanes exceeded shutdown bound; killing active child groups")
                self._kill_active_process_groups()
                for lane in alive:
                    lane.join(timeout=2.0)
            alive = [lane for lane in lanes if lane.is_alive()]
            if alive:
                logger.critical("Worker lane did not stop after child kill; exiting for spool recovery")
                # Daemon lane threads are intentionally not allowed to outlive the worker
                # lock owner. The next service process will reap any claim without status.
                os._exit(1)  # noqa: PLR1722 - last-resort bounded shutdown
            self._mark_pending_on_shutdown()
            if self._identity_updated:
                try:
                    self._remove_worker_identity()
                except OSError:
                    if reservation_required(self.config.max_concurrency):
                        raise
                    logger.warning("Could not remove optional single-slot worker identity on shutdown")
            self._release_lock()
            logger.info("Agent worker stopped")
        return 0

    def _reservation_control_uid(self) -> int:
        if self.config.reservation_control_uid is not None:
            return self.config.reservation_control_uid
        try:
            # The spool is owned by the isolated executor, not the supervisor.
            # Trust only the fixed, locally provisioned control account; never
            # infer the reservation writer from a shared directory or group.
            return pwd.getpwnam("jarvis-core").pw_uid
        except KeyError as exc:
            raise RuntimeError("multi-slot worker requires the jarvis-core control account") from exc

    def _on_signal(self, _signum, _frame) -> None:
        self._stop.set()

    def _shared_usage_snapshot(self) -> dict[str, Any]:
        try:
            return capture_worker_usage_snapshot(
                worker_epoch=self._worker_epoch,
                pid=os.getpid(),
            )
        except Exception:  # noqa: BLE001 - observability must not stop execution
            logger.exception("Could not sample the shared worker cgroup")
            return unknown_worker_usage_snapshot(
                worker_epoch=self._worker_epoch,
                pid=os.getpid(),
                reason="capture_error",
            )

    def _write_worker_identity(self) -> None:
        shared_usage = self._shared_usage_snapshot()
        try:
            atomic_write_json(
                self.worker_root / WORKER_USAGE_FILENAME,
                shared_usage,
                root=self.worker_root,
                mode=0o660,
            )
        except (OSError, WorkerProtocolError):
            logger.warning("Could not publish shared worker usage snapshot")
        with reservation_guard(self.worker_root):
            atomic_write_json(
                self.worker_root / "worker-identity.json",
                {
                    "worker_epoch": self._worker_epoch,
                    "pid": os.getpid(),
                    "heartbeat_at": _now(),
                    "max_concurrency": self.config.max_concurrency,
                    "cpu_limit": self.config.cpu_limit,
                    "memory_limit_mb": self.config.memory_limit_mb,
                },
                root=self.worker_root,
                mode=0o660,
            )
        self._identity_updated = time.monotonic()
        self._identity_attempted = self._identity_updated

    def _refresh_worker_identity(self, *, best_effort: bool = False) -> None:
        now = time.monotonic()
        if now - self._identity_attempted < max(1, self.config.heartbeat_seconds):
            return
        self._identity_attempted = now
        try:
            self._write_worker_identity()
        except OSError:
            if not best_effort:
                raise
            logger.warning("Could not publish optional single-slot worker identity; worker remains active")
            return
        self._publish_process_readiness()

    def _publish_process_readiness(self) -> None:
        # Called by the coordinator before it assigns new lanes; lane threads
        # cannot introduce an in-flight task while this sampling runs.
        with self._inflight_lock:
            has_inflight = bool(self._inflight)
        pid = os.getpid()
        count, reason = idle_process_evidence(pid=pid, has_inflight=has_inflight)
        try:
            atomic_write_json(
                self.worker_root / SNAPSHOT,
                {
                    "worker_epoch": self._worker_epoch,
                    "pid": pid,
                    "measured_at": _now(),
                    "other_process_count": count,
                    "reason": reason,
                },
                root=self.worker_root,
                mode=0o660,
            )
        except (OSError, WorkerProtocolError):
            logger.warning("Could not publish optional idle worker process evidence")

    def _remove_worker_identity(self) -> None:
        path = self.worker_root / "worker-identity.json"
        remove_usage_snapshot = False
        with reservation_guard(self.worker_root):
            identity = read_json(path, root=self.worker_root, allowed_uids={os.getuid()}, max_bytes=1024)
            if identity is not None and identity.get("worker_epoch") == self._worker_epoch:
                with suppress(OSError):
                    path.unlink()
                remove_usage_snapshot = True
        if remove_usage_snapshot:
            with suppress(OSError):
                (self.worker_root / WORKER_USAGE_FILENAME).unlink()

    def _service_reservations(self) -> None:
        if self._control_uid is None:
            return
        try:
            directories = sorted(self.tasks_root.iterdir())
        except OSError:
            return
        for directory in directories:
            if not directory.is_dir():
                continue
            request = read_reservation_request(
                self.worker_root,
                directory.name,
                allowed_uids={self._control_uid},
            )
            if request is None:
                continue
            if request["state"] == "release":
                write_reservation_ack(
                    self.worker_root,
                    request,
                    control_uid=self._control_uid,
                    state="released",
                    reason="cancelled",
                    worker_epoch=self._worker_epoch,
                    memory_current_bytes=None,
                    memory_max_bytes=None,
                )
                continue
            ack = read_reservation_ack(self.worker_root, request, allowed_uids={os.getuid()})
            if ack is not None and ack["state"] == "reserved" and ack["worker_epoch"] == self._worker_epoch:
                continue
            with self._reservation_lock:
                self._evaluate_reservation(request)

    def _evaluate_reservation(self, request: dict[str, Any]) -> bool:
        try:
            memory = read_worker_slice_memory()
        except WorkerMemoryUnavailable:
            write_reservation_ack(
                self.worker_root,
                request,
                control_uid=self._control_uid,
                state="rejected",
                reason="memory_unknown",
                worker_epoch=self._worker_epoch,
                memory_current_bytes=None,
                memory_max_bytes=None,
            )
            return False
        reserved = self._reserved_bytes(excluding=request["task_id"])
        threshold = memory.maximum_bytes - self.config.memory_safety_margin_bytes
        decision = decide_additional_lanes(
            memory,
            reserved_bytes=reserved,
            reservation_per_lane_bytes=request["reservation_bytes"],
            pressure_threshold_bytes=threshold,
        )
        if decision.allowed:
            write_reservation_ack(
                self.worker_root,
                request,
                control_uid=self._control_uid,
                state="reserved",
                reason="within_budget",
                worker_epoch=self._worker_epoch,
                memory_current_bytes=memory.current_bytes,
                memory_max_bytes=memory.maximum_bytes,
                total_reserved_bytes=reserved,
                pressure_threshold_bytes=threshold,
            )
            return True
        write_reservation_ack(
            self.worker_root,
            request,
            control_uid=self._control_uid,
            state="rejected",
            reason="memory_pressure",
            worker_epoch=self._worker_epoch,
            memory_current_bytes=memory.current_bytes,
            memory_max_bytes=memory.maximum_bytes,
            total_reserved_bytes=reserved,
            pressure_threshold_bytes=threshold if threshold > 0 else None,
        )
        return False

    def _reserved_bytes(self, *, excluding: str) -> int:
        total = 0
        for directory in self.tasks_root.iterdir():
            task_id = directory.name
            if task_id == excluding or not directory.is_dir():
                continue
            if (directory / "status.json").exists():
                continue
            active = self._active_reservations.get(task_id)
            if active is not None:
                reserved_bytes, pid = active
                sample = sample_process_tree(pid)
                total += max(0, reserved_bytes - sample.rss_bytes)
                continue
            if self._control_uid is None:
                continue
            request = read_reservation_request(
                self.worker_root,
                task_id,
                allowed_uids={self._control_uid},
            )
            if request is None or request["state"] != "reserve":
                continue
            ack = read_reservation_ack(self.worker_root, request, allowed_uids={os.getuid()})
            if ack is not None and ack["state"] == "reserved" and ack["worker_epoch"] == self._worker_epoch:
                total += request["reservation_bytes"]
        return total

    def _reservation_for(self, directory: Path) -> dict[str, Any] | None:
        if self._control_uid is None:
            return None
        request = read_reservation_request(
            self.worker_root,
            directory.name,
            allowed_uids={self._control_uid},
        )
        if request is None or request["state"] != "reserve":
            return None
        ack = read_reservation_ack(self.worker_root, request, allowed_uids={os.getuid()})
        if verify_reservation(request, ack, expected_worker_epoch=self._worker_epoch) is None:
            return None
        return request

    def _reservation_is_current(self, directory: Path) -> bool:
        if self._control_uid is None:
            return False
        return self._reservation_for(directory) is not None

    def _worker_identity_is_current(self) -> bool:
        identity = read_json(
            self.worker_root / "worker-identity.json",
            root=self.worker_root,
            allowed_uids={os.getuid()},
            max_bytes=1024,
        )
        return (
            identity is not None
            and identity.get("worker_epoch") == self._worker_epoch
            and identity.get("pid") == os.getpid()
            and identity.get("max_concurrency") == self.config.max_concurrency
        )

    def _has_memory_headroom(self, request: dict[str, Any]) -> bool:
        """Fail closed before spawn without publishing a second, stale ACK."""
        try:
            memory = read_worker_slice_memory()
        except WorkerMemoryUnavailable:
            return False
        reserved = self._reserved_bytes(excluding=request["task_id"])
        threshold = memory.maximum_bytes - self.config.memory_safety_margin_bytes
        return decide_additional_lanes(
            memory,
            reserved_bytes=reserved,
            reservation_per_lane_bytes=request["reservation_bytes"],
            pressure_threshold_bytes=threshold,
        ).allowed

    def _run_lane(self) -> None:
        while True:
            item = self._lane_queue.get()
            if item is None:
                self._lane_queue.task_done()
                return
            spec_path, directory = item
            try:
                self._run_spec(spec_path, directory)
            except Exception as exc:  # noqa: BLE001 - persist an isolated lane failure
                logger.exception("Worker lane failed for %s", directory.name)
                with suppress(Exception):
                    self._write_status(
                        directory,
                        {
                            "state": "failed",
                            "stop_reason": "worker_lane_error",
                            "exit_code": None,
                            "started_at": None,
                            "finished_at": _now(),
                            "error": str(exc)[:1000],
                        },
                    )
            finally:
                with self._inflight_lock:
                    self._inflight.discard(directory)
                self._lane_queue.task_done()
                self._lane_changed.set()

    def _kill_active_process_groups(self) -> None:
        with self._active_processes_lock:
            pgids = tuple(self._active_processes.values())
        for pgid in pgids:
            self._governor.terminate_group(pgid, signal.SIGKILL)

    def _mark_pending_on_shutdown(self) -> None:
        tasks = sorted(self.tasks_root.iterdir()) if self.tasks_root.exists() else []
        for directory in tasks:
            spec_path = directory / "launch.json"
            if not directory.is_dir() or not spec_path.exists() or (directory / "status.json").exists():
                continue
            try:
                if (directory / "claimed").exists():
                    self._reap_claimed(directory)
                else:
                    self._write_stopped_before_start(directory, "worker_shutdown")
            except Exception:
                logger.exception("Could not finalize pending task during shutdown: %s", directory.name)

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
            return self._reap_claimed(directory)
        spec = read_json(spec_path, root=self.worker_root, allowed_uids=None, max_bytes=256 * 1024)
        if spec is None:
            self._write_status(directory, {"state": "failed", "stop_reason": "invalid_spec", "exit_code": None})
            return True
        try:
            validate_spec_paths(spec, self.worker_root)
        except WorkerProtocolError as exc:
            self._write_status(directory, {"state": "failed", "stop_reason": "invalid_spec", "error": str(exc)})
            return True
        reservation = None
        if reservation_required(self.config.max_concurrency):
            reservation = self._reservation_for(directory)
            if reservation is None:
                self._write_admission_deferred(directory, "reservation_lost")
                return True
        return self._execute(spec, directory, reservation_request=reservation)

    def _reap_claimed(self, directory: Path) -> bool:
        status_path = directory / "status.json"
        if status_path.exists():
            return False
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

    def _execute(
        self,
        spec: dict[str, Any],
        directory: Path,
        *,
        reservation_request: dict[str, Any] | None = None,
    ) -> bool:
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
        is_agy = spec.get("executor") == antigravity.EXECUTOR
        is_pooled = is_agy and antigravity.is_pool_path(workdir)
        expected_result = spec.get("expected_result", "auto")
        exclusive = self.config.antigravity_pool_enabled
        baseline = None
        evidence = None
        diagnostic = None
        provider_quota: dict[str, Any] = {"before": None, "after": None} if is_agy else {}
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

        def write_status(payload: dict[str, Any]) -> None:
            if is_pooled and exclusive:
                if antigravity_containment.exclusive_cgroup_empty():
                    payload["pool_release"] = {
                        "proof": antigravity_containment.PROOF,
                        "task_id": spec["task_id"],
                        "run_id": spec["run_id"],
                        "workdir": str(workdir),
                    }
                elif payload.get("state") == "completed":
                    payload["state"] = "failed"
                    payload["stop_reason"] = "antigravity_pool_cleanup_unverified"
            self._write_status(directory, payload)

        try:
            if expected_result not in antigravity.EXPECTED_RESULTS or (not is_agy and expected_result != "auto"):
                self._write_status(directory, {"state": "failed", "stop_reason": "invalid_expected_result"})
                return True
            if is_agy and is_pooled != exclusive:
                self._write_status(directory, {"state": "failed", "stop_reason": "antigravity_pool_mode_mismatch"})
                return True
            if exclusive and not antigravity_containment.exclusive_cgroup_empty():
                self._write_status(directory, {"state": "failed", "stop_reason": "worker_containment_unverified"})
                return True
            cancel_reason = _read_cancel(self.worker_root, cancel_path)
            if self._stop.is_set() or cancel_reason:
                stopped_reason = cancel_reason or "worker_shutdown"
                if is_pooled:
                    state = {"cancelled": "cancelled", "timeout": "failed", "memory_limit": "failed"}.get(
                        stopped_reason, "interrupted"
                    )
                    write_status({"state": state, "stop_reason": stopped_reason, "finished_at": _now()})
                else:
                    self._write_stopped_before_start(directory, stopped_reason)
                return True
            for path in (stdout_path, stderr_path):
                path.touch(mode=0o660, exist_ok=True)
            stdout_handle = open(stdout_path, "wb")  # noqa: SIM115 - closed in finally
            stderr_handle = open(stderr_path, "wb")  # noqa: SIM115 - closed in finally
            env = self._task_child_environment(workdir, directory / "tmp")
            env["GIT_TERMINAL_PROMPT"] = "0"
            os.makedirs(directory / "tmp", mode=0o700, exist_ok=True)
            if not is_agy and self.config.antigravity_binary == spec["argv"][0]:
                raise WorkerProtocolError("Antigravity invocation requires its dedicated executor")
            if is_agy:
                stop_reason = self._prepare_antigravity(spec, env, workdir)
                if stop_reason:
                    write_status(
                        {
                            "state": "failed",
                            "stop_reason": stop_reason,
                            "finished_at": _now(),
                            "quota_before": quota_before,
                            "quota_after": quota_after,
                            **({"provider_quota": provider_quota} if is_agy else {}),
                        },
                    )
                    return True
                baseline = antigravity_evidence.snapshot(workdir, env)
                if antigravity.is_pool_path(workdir) and (
                    baseline is None or baseline.dirty or baseline.commit.decode("ascii") != spec.get("base_sha")
                ):
                    write_status(
                        {
                            "state": "failed",
                            "stop_reason": "antigravity_pool_checkout_unverified",
                            "finished_at": _now(),
                        }
                    )
                    return True
                if (
                    not self._stop.is_set()
                    and not _read_cancel(self.worker_root, cancel_path)
                    and timeout_seconds - (time.monotonic() - active_started) > antigravity.QUOTA_TIMEOUT + 1
                ):
                    provider_quota["before"] = antigravity.observe_quota(
                        spec["argv"][0], Path(env["HOME"]), tmpdir=directory / "tmp"
                    )
                limits_before_observation = UsageLimitsObservation(_now(), "unknown", None)
            else:
                limits_before_observation = self._usage_limits(spec["argv"][0], workdir, directory)
            limits_before = limits_before_observation.data
            quota_before = snapshot_from_limits(
                limits_before,
                provider=provider,
                subscription=subscription,
                measured_at=limits_before_observation.measured_at,
                status=limits_before_observation.status,
            )
            cancel_reason = _read_cancel(self.worker_root, cancel_path)
            if self._stop.is_set() or cancel_reason:
                stopped_reason = cancel_reason or "worker_shutdown"
                if is_pooled:
                    state = {"cancelled": "cancelled", "timeout": "failed", "memory_limit": "failed"}.get(
                        stopped_reason, "interrupted"
                    )
                    write_status({"state": state, "stop_reason": stopped_reason, "finished_at": _now()})
                else:
                    self._write_stopped_before_start(directory, stopped_reason)
                return True
            if is_agy and time.monotonic() - active_started >= timeout_seconds:
                write_status(
                    {
                        "state": "failed",
                        "stop_reason": "timeout",
                        "finished_at": _now(),
                        "quota_before": quota_before,
                        "quota_after": quota_after,
                        **({"provider_quota": provider_quota} if is_agy else {}),
                    },
                )
                return True
            if is_agy and (profile_error := antigravity.subscription_profile_error(Path(env["HOME"]))):
                write_status({"state": "failed", "stop_reason": f"{profile_error}_before_spawn", "finished_at": _now()})
                return True
            if exclusive and not antigravity_containment.exclusive_cgroup_empty():
                self._write_status(directory, {"state": "failed", "stop_reason": "worker_containment_unverified"})
                return True
            spawn_kwargs = {
                "args": spec["argv"],
                "cwd": str(workdir),
                "env": env,
                "stdin": subprocess.DEVNULL,
                "stdout": stdout_handle,
                "stderr": stderr_handle,
                "start_new_session": True,
                "close_fds": True,
            }
            if reservation_request is None and reservation_required(self.config.max_concurrency):
                self._write_admission_deferred(directory, "reservation_lost")
                return True
            if reservation_request is None:
                process = subprocess.Popen(**spawn_kwargs)
            else:
                with self._reservation_lock, reservation_guard(self.worker_root):
                    fresh_request = self._reservation_for(directory)
                    if (
                        fresh_request is None
                        or fresh_request != reservation_request
                        or not self._worker_identity_is_current()
                        or self._stop.is_set()
                        or _read_cancel(self.worker_root, cancel_path)
                        or not self._has_memory_headroom(fresh_request)
                    ):
                        self._write_admission_deferred(directory, "worker_memory_pressure")
                        return True
                    process = subprocess.Popen(**spawn_kwargs)
                    self._active_reservations[fresh_request["task_id"]] = (
                        fresh_request["reservation_bytes"],
                        process.pid,
                    )
            # Only a successfully spawned provider process counts as started.
            # In particular, a launch OSError must not produce task.started.
            started_at = _now()
            pgid = process.pid
            with suppress(OSError):
                pgid = os.getpgid(process.pid)
            with self._active_processes_lock:
                self._active_processes[str(directory)] = pgid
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
                    **({"provider_quota": provider_quota} if is_agy else {}),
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
                if self._stop.is_set():
                    reason = "worker_shutdown"
                    break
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
                session = (antigravity.read_session_id if is_agy else read_session_id)(stdout_path)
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
                            **({"provider_quota": provider_quota} if is_agy else {}),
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
            agy_result = antigravity.parse_output(stdout_path) if is_agy else None
            parsed = agy_result if agy_result is not None else parse_jsonl_stdout(stdout_path)
            session_id = parsed.session_id or session_id
            summary = parsed.summary or ("" if is_agy else read_tail(stdout_path, self.config.log_tail_bytes))
            if agy_result is not None:
                diagnostic = agy_result.diagnostic or antigravity.classify_stderr(
                    read_tail(stderr_path, self.config.log_tail_bytes)
                )
                after = (
                    antigravity_evidence.snapshot(workdir, env, expected=baseline)
                    if baseline is not None and not self._stop.is_set()
                    else None
                )
                evidence = antigravity_evidence.delivery_evidence(
                    baseline, after, response_present=bool(summary.strip())
                )
            expectation_failure = antigravity.expected_result_failure(expected_result, evidence)
            if reason in {"cancelled", "worker_shutdown", "timeout", "memory_limit"}:
                status = {
                    "cancelled": "cancelled",
                    "worker_shutdown": "interrupted",
                    "timeout": "failed",
                    "memory_limit": "failed",
                }[reason]
                stop_reason = reason
            elif diagnostic:
                status = "failed"
                stop_reason = (
                    f"{diagnostic}_partial" if evidence and evidence["worktree"] == "changes_present" else diagnostic
                )
                summary = ""
            elif agy_result is not None and (
                exit_code != 0
                or not agy_result.terminal_observed
                or agy_result.provider_stop_reason != "SUCCESS"
                or (agy_result.actual_model is not None and agy_result.actual_model != spec["model"])
            ):
                status, stop_reason = "failed", "antigravity_result_unverified"
                summary = ""
            elif expectation_failure:
                status, stop_reason = "failed", expectation_failure
            elif evidence and not evidence["response_present"] and evidence["worktree"] != "changes_present":
                status = "failed"
                stop_reason = (
                    "antigravity_no_delivery"
                    if evidence["worktree"] == "no_changes"
                    else "antigravity_delivery_unverified"
                )
            elif exit_code == 0:
                status, stop_reason = "completed", "exit_0"
            else:
                status, stop_reason = "failed", "exit_nonzero"

            export_ok = False
            if not is_agy and session_id and status in {"completed", "failed"}:
                export_ok = self._export_session(spec["argv"][0], session_id, workdir, session_export_path, directory)
            export_info = None
            if export_ok:
                export_info = OpenCodeAdapter.session_export_info(session_export_path)
            if (
                is_agy
                and not self._stop.is_set()
                and reason != "worker_shutdown"
                and (not exclusive or antigravity_containment.exclusive_cgroup_empty())
            ):
                provider_quota["after"] = antigravity.observe_quota(
                    spec["argv"][0], Path(env["HOME"]), tmpdir=directory / "tmp"
                )
            limits_after_observation = (
                UsageLimitsObservation(_now(), "worker_shutdown", None)
                if self._stop.is_set() or reason == "worker_shutdown"
                else (
                    UsageLimitsObservation(_now(), "unknown", None)
                    if is_agy
                    else self._usage_limits(spec["argv"][0], workdir, directory)
                )
            )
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
            actual_model = agy_result.actual_model if agy_result else None
            actual_reasoning = agy_result.actual_effort if agy_result else None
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
                **({"provider_quota": provider_quota} if is_agy else {}),
                **({"provider_outcome": {**evidence, "diagnostic": diagnostic}} if evidence is not None else {}),
                "session_export_path": str(session_export_path) if export_ok else None,
                "error": parsed.errors[0] if parsed.errors else None,
                "worker_pid": os.getpid(),
                "child_pid": process.pid,
                "child_pgid": pgid,
            }
            write_status(status_payload)
        except Exception as exc:  # noqa: BLE001 - worker must persist a final status
            if process is not None and process.poll() is None:
                self._terminate(process, process.pid)
            write_status(
                {
                    "state": "failed",
                    "stop_reason": "worker_error",
                    "exit_code": None,
                    "started_at": started_at,
                    "finished_at": _now(),
                    "quota_before": quota_before,
                    "quota_after": quota_after,
                    **({"provider_quota": provider_quota} if is_agy else {}),
                    "error": str(exc)[:1000],
                },
            )
            logger.exception("Agent worker failed for %s", spec.get("task_id"))
        finally:
            if process is not None:
                with self._active_processes_lock:
                    self._active_processes.pop(str(directory), None)
                if reservation_request is not None:
                    with self._reservation_lock:
                        self._active_reservations.pop(reservation_request["task_id"], None)
            if stdout_handle is not None:
                stdout_handle.close()
            if stderr_handle is not None:
                stderr_handle.close()
        return True

    def _write_admission_deferred(self, directory: Path, reason: str) -> None:
        self._write_status(
            directory,
            {
                "state": "deferred",
                "stop_reason": reason,
                "started_at": None,
                "finished_at": _now(),
                "exit_code": None,
                "error": reason,
            },
        )

    def _write_stopped_before_start(self, directory: Path, reason: str) -> None:
        state = {
            "cancelled": "cancelled",
            "worker_shutdown": "interrupted",
            "timeout": "failed",
            "memory_limit": "failed",
        }.get(reason, "cancelled")
        self._write_status(
            directory,
            {
                "state": state,
                "stop_reason": reason,
                "exit_code": None,
                "started_at": None,
                "finished_at": _now(),
                "duration_ms": 0,
                "active_seconds": 0.0,
                "session_id": None,
                "summary": f"task stopped before provider process start: {reason}",
                "usage": {},
                "resource_usage": {},
                "error": reason,
                "worker_pid": os.getpid(),
                "child_pid": None,
                "child_pgid": None,
            },
        )

    def _prepare_antigravity(self, spec: dict[str, Any], env: dict[str, str], workdir: Path) -> str | None:
        binary, home = self.config.antigravity_binary, self.config.antigravity_home
        if not binary or not Path(binary).is_absolute():
            return "antigravity_worker_binary_unconfigured"
        if spec["argv"][0] != binary:
            return "antigravity_worker_binary_mismatch"
        if home is None or not home.is_absolute() or home.resolve() == Path(self.config.home).resolve():
            return "antigravity_worker_home_unverified"
        if profile_error := antigravity.subscription_profile_error(home):
            return profile_error
        model = spec.get("model")
        if (
            not isinstance(model, str)
            or not model.startswith("antigravity/")
            or not antigravity.SLUG_RE.fullmatch(model.split("/", 1)[1])
            or spec["argv"][:-1] != antigravity.argv_prefix(binary, model)
            or not spec["argv"][-1].startswith("Task specification:\n\n")
        ):
            return "antigravity_invalid_invocation"
        policy_error = antigravity.workspace_policy_error(
            home,
            workdir,
            require_trusted=(self.config.antigravity_require_trusted_worktree or antigravity.is_pool_path(workdir)),
        )
        if policy_error:
            return policy_error
        models, version = antigravity.catalog(binary, home)
        atomic_write_json(
            self.worker_root / antigravity.CATALOG_FILENAME,
            {"models": models, "version": version, "checked_at": _now()},
            root=self.worker_root,
        )
        if models is None:
            return "antigravity_catalog_unavailable"
        if model.split("/", 1)[1] not in models:
            return "antigravity_model_unavailable"
        env["HOME"] = str(home)
        env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
        return None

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
