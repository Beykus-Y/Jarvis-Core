"""Independent agent supervisor.

The supervisor is a separate process from the MCP server. It owns the child
process group, heartbeat, timeout, cancellation, resource sampling, final
classification, and event emission. The MCP request only creates a queued row.
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import os
import signal
import socket
import stat
import struct
import subprocess
import time
from contextlib import suppress
from pathlib import Path
from typing import Any

from ..config import Settings
from ..db import Database
from ..events import EventService
from ..maintenance import MaintenanceError, MaintenanceFenced, MaintenanceGate
from ..secrets import SecretBox
from ..timeutil import isoformat, parse_iso, utcnow
from ..webhooks import WebhookPolicy, WebhookSender
from . import antigravity
from .antigravity_containment import PROOF as AGY_POOL_RELEASE_PROOF
from .antigravity_pool import AntigravityPool
from .git_sync import ProjectGitSync, project_sync_lock, validate_remote_branch
from .git_sync_ipc import MAX_FRAME, same_user, socket_path
from .opencode import OpenCodeAdapter, parse_jsonl_stdout, read_session_id
from .publisher import AgentEventPublisher
from .quota import normalize_snapshot, snapshot_from_limits, unknown_snapshot
from .repository import TERMINAL_STATUSES, AgentRepository
from .resources import ProcessTracker, ResourceGovernor
from .util import (
    allowed_spool_uids,
    disk_usage,
    ensure_shared_dir,
    read_tail,
    resolve_project,
    safe_child_path,
    secure_is_regular,
    secure_read_json,
    secure_read_text,
)
from .worker_protocol import (
    atomic_write_json,
    build_spec,
    validate_spec_paths,
    write_cancel,
)
from .worker_protocol import (
    task_dir as worker_task_dir,
)
from .worker_reservation import (
    DEFAULT_RESERVATION_BYTES,
    MAX_TTL_SECONDS,
    VerifiedReservation,
    make_reservation_request,
    read_reservation_ack,
    read_reservation_request,
    renew_reservation_request,
    reservation_guard,
    reservation_required,
    verify_reservation,
    write_reservation_request,
)
from .worktrees import WorktreeManager

logger = logging.getLogger(__name__)


class AgentSupervisor:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.maintenance = MaintenanceGate(settings.data_dir / "maintenance.sqlite3")
        self.db = Database(settings.database_path)
        self.secret_box = SecretBox(settings.secret_key_path)
        policy = WebhookPolicy(allow_loopback_http=settings.allow_loopback_http_webhooks)
        sender = WebhookSender(policy, timeout_seconds=settings.webhook_timeout_seconds)
        self.events = EventService(self.db, self.secret_box, sender, settings, maintenance=self.maintenance)
        self.repository = AgentRepository(self.db)
        self.publisher = AgentEventPublisher(self.db, self.events, self.repository)
        self.adapter = OpenCodeAdapter(settings)
        self.worktrees = WorktreeManager(settings)
        self.antigravity_pool = (
            AntigravityPool(
                settings, self.worktrees, stopped=self._pooled_task_stopped, set_archive=self._record_pool_archive
            )
            if settings.antigravity_pool_size
            else None
        )
        self.governor = ResourceGovernor(
            cpu_limit=settings.agent_cpu_limit,
            memory_limit_mb=settings.agent_memory_limit_mb,
        )
        self._stop = asyncio.Event()
        self._active: dict[str, asyncio.Task[None]] = {}
        self._reservations: dict[str, dict[str, Any]] = {}
        self._claimed_reservations: set[str] = set()
        self._trackers: dict[str, ProcessTracker] = {}
        self._memory_violation = False
        self._lock_handle = None
        self._monitor_task: asyncio.Task[None] | None = None
        self._state_task: asyncio.Task[None] | None = None
        self._last_models_update = 0.0
        self._available_models: list[str] | None = None
        self._spool_uids = allowed_spool_uids(settings.executor_user)
        self._git_sync_server: asyncio.AbstractServer | None = None
        self._git_sync_socket = socket_path(settings.data_dir)
        self._git_sync_socket_identity: tuple[int, int] | None = None

    # --------------------------------------------------------------------- lifecycle

    async def run(self) -> int:
        if not self._acquire_lock():
            logger.error("Another Jarvis Core supervisor already holds the lock")
            return 1
        database_open = False
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            with suppress(NotImplementedError):
                loop.add_signal_handler(sig, self._stop.set)
        background_started = False
        logger.info("Agent supervisor waiting on maintenance fence")
        try:
            try:
                self.maintenance.initialize()
                await self._start_git_sync_server()
            except MaintenanceError:
                logger.exception("Maintenance state unavailable during supervisor startup")
            while not self._stop.is_set():
                try:
                    mode = self.maintenance.status()["mode"]
                except MaintenanceError:
                    mode = "error"
                if mode in {"normal", "draining"} and not database_open:
                    self.db.open()
                    database_open = True
                    await asyncio.to_thread(self.maintenance.clear_worker_activity)
                if mode in {"normal", "draining"} and not background_started:
                    self.secret_box.load()
                    await self._recover()
                    self._monitor_task = asyncio.create_task(self._monitor_loop(), name="jarvis-agent-monitor")
                    background_started = True
                if mode == "normal" and background_started:
                    if self.events._worker is None:
                        await self.events.start_worker()
                    if self._state_task is None:
                        self._state_task = asyncio.create_task(self._state_loop(), name="jarvis-agent-state")
                elif mode == "draining" and background_started:
                    if self.events._worker is not None:
                        await self.events.stop_worker()
                    if self._state_task is not None:
                        await asyncio.gather(self._state_task, return_exceptions=True)
                        self._state_task = None
                if mode != "normal":
                    await self._release_pending_reservations()
                if mode in {"health_only", "error"}:
                    if self._active:
                        self._reap_finished()
                    if background_started and not self._active:
                        await self._stop_background()
                        background_started = False
                    if database_open and not self._active and not background_started:
                        self.db.close()
                        database_open = False
                    await asyncio.sleep(self.settings.supervisor_poll_seconds)
                    continue
                self._reap_finished()
                await self._release_stale_pending_reservations()
                if self.settings.agent_max_concurrency > 1 and not self.settings.worker_isolated:
                    logger.error("Concurrency above one requires the isolated executor worker")
                    await asyncio.sleep(self.settings.supervisor_poll_seconds)
                    continue
                while len(self._active) < self.settings.agent_max_concurrency:
                    queued_id = self.repository.next_queued_id()
                    if queued_id is None or queued_id in self._active:
                        # The previous deferred handler still owns the claim
                        # until its spool cleanup and reservation release end.
                        break
                    reservation_proof = None
                    if reservation_required(self.settings.agent_max_concurrency):
                        queued_task = self.repository.get_if_exists(queued_id)
                        if queued_task is None or queued_task["status"] != "queued" or queued_task["cancel_requested"]:
                            await self._release_task_reservation(queued_id)
                            break
                        try:
                            reservation_proof = self._verified_task_reservation(queued_task)
                        except (OSError, ValueError, RuntimeError):
                            logger.info("Worker reservation is unavailable for queued task %s", queued_id)
                            break
                        if reservation_proof is None:
                            await self._release_stale_pending_reservations()
                            break
                    try:
                        activity_token = await asyncio.to_thread(self.maintenance.start_worker_activity, queued_id)
                    except Exception:
                        break
                    task = (
                        self._claim_current_reservation(reservation_proof)
                        if reservation_proof is not None
                        else self.repository.claim_next()
                    )
                    if task is None:
                        await asyncio.to_thread(self.maintenance.finish_worker_activity, activity_token)
                        if reservation_proof is not None:
                            await self._release_task_reservation(queued_id)
                        break
                    if reservation_proof is not None:
                        self._claimed_reservations.add(task["id"])
                    worker = asyncio.create_task(
                        self._run_task_with_activity(task, activity_token), name=f"agent-task-{task['id']}"
                    )
                    self._active[task["id"]] = worker
                await asyncio.sleep(self.settings.supervisor_poll_seconds)
        finally:
            await self._stop_git_sync_server()
            await self._shutdown_active()
            await self._release_pending_reservations()
            await self._stop_background()
            if database_open:
                self.db.close()
            self._release_lock()
            logger.info("Agent supervisor stopped")
        return 0

    async def _start_git_sync_server(self) -> None:
        path = self._git_sync_socket
        if isinstance(path, bytes):
            self._git_sync_server = await asyncio.start_unix_server(
                self._handle_git_sync_request, path=path, limit=MAX_FRAME + 1
            )
            return
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        try:
            info = path.lstat()
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
                raise RuntimeError("refusing unsafe project-sync socket path")
            path.unlink()
        self._git_sync_server = await asyncio.start_unix_server(
            self._handle_git_sync_request, path=str(path), limit=MAX_FRAME + 1
        )
        os.chmod(path, 0o600)
        info = path.lstat()
        self._git_sync_socket_identity = (info.st_dev, info.st_ino)

    async def _stop_git_sync_server(self) -> None:
        server, self._git_sync_server = self._git_sync_server, None
        if server is not None:
            server.close()
            await server.wait_closed()
        if isinstance(self._git_sync_socket, Path):
            with suppress(FileNotFoundError):
                info = self._git_sync_socket.lstat()
                if (
                    stat.S_ISSOCK(info.st_mode)
                    and info.st_uid == os.getuid()
                    and self._git_sync_socket_identity == (info.st_dev, info.st_ino)
                ):
                    self._git_sync_socket.unlink()
        self._git_sync_socket_identity = None

    async def _handle_git_sync_request(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        response: dict[str, Any] = {"ok": False, "evidence": None, "error": "invalid_request"}
        try:
            sock = writer.get_extra_info("socket")
            if sock is None or not hasattr(socket, "SO_PEERCRED"):
                raise ValueError("peer credentials unavailable")
            _pid, uid, _gid = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            if not same_user(uid):
                raise ValueError("untrusted peer")
            raw = await asyncio.wait_for(reader.readline(), timeout=2)
            if not raw.endswith(b"\n") or len(raw) > MAX_FRAME:
                raise ValueError("invalid frame")
            request = json.loads(raw[:-1])
            if not isinstance(request, dict) or set(request) != {"version", "action", "project", "branch"}:
                raise ValueError("invalid request fields")
            if request["version"] != 1 or request["action"] != "sync_project":
                raise ValueError("unsupported request")
            project, branch = request["project"], validate_remote_branch(request["branch"])
            if not isinstance(project, str):
                raise ValueError("invalid project")
            project_path = resolve_project(self.settings, project)
            evidence = await asyncio.to_thread(self._sync_project_with_lease, project, project_path, branch)
            response = {"ok": True, "evidence": evidence, "error": None}
        except (MaintenanceError, MaintenanceFenced):
            response["error"] = "maintenance_fenced"
        except Exception:  # noqa: BLE001 - RPC response never exposes paths or git diagnostics
            logger.info("Rejected or failed bounded project sync request")
        try:
            writer.write(json.dumps(response, separators=(",", ":")).encode() + b"\n")
            await writer.drain()
        except (ConnectionError, OSError):
            pass
        finally:
            writer.close()
            with suppress(ConnectionError, OSError):
                await writer.wait_closed()

    def _sync_project_with_lease(self, project: str, project_path: Path, branch: str) -> dict[str, Any]:
        # Lock first; never hold the SQLite admission transaction across IPC/fetch.
        with project_sync_lock(self.settings.data_dir / "agent-git-locks", project, timeout_seconds=5):
            token = self.maintenance.start_background_activity("project_sync", allow_draining=False)
            try:
                return ProjectGitSync().sync(project_path, branch)
            finally:
                self.maintenance.finish_worker_activity(token)

    async def _run_task_with_activity(self, task: dict[str, Any], token: str) -> None:
        task_id = task["id"]
        renewal = None
        if task_id in self._claimed_reservations:
            renewal = asyncio.create_task(self._reservation_heartbeat(task_id))
        try:
            await self._run_task(task)
        finally:
            if renewal is not None:
                renewal.cancel()
                await asyncio.gather(renewal, return_exceptions=True)
            self._claimed_reservations.discard(task_id)
            await self._release_task_reservation(task_id)
            await asyncio.to_thread(self.maintenance.finish_worker_activity, token)

    def _ensure_task_reservation(self, task: dict[str, Any]) -> dict[str, Any]:
        root = self.settings.worker_root
        if root is None:
            raise RuntimeError("isolated worker root is required for reservation admission")
        task_id, run_id = task["id"], task["run_id"]
        directory = worker_task_dir(root, task_id)
        ensure_shared_dir(directory, self.settings.executor_group)
        request = self._reservations.get(task_id)
        if request is not None and request["run_id"] != run_id:
            self._write_reservation_release(request)
            request = None
        if request is None:
            request = make_reservation_request(
                task_id=task_id,
                run_id=run_id,
                reservation_bytes=DEFAULT_RESERVATION_BYTES,
                ttl_seconds=MAX_TTL_SECONDS,
            )
        else:
            remaining = parse_iso(request["expires_at"]).timestamp() - time.time()
            if remaining <= 0:
                request = make_reservation_request(
                    task_id=task_id,
                    run_id=run_id,
                    reservation_bytes=DEFAULT_RESERVATION_BYTES,
                    ttl_seconds=MAX_TTL_SECONDS,
                )
            elif remaining <= MAX_TTL_SECONDS / 2:
                request = renew_reservation_request(request, ttl_seconds=MAX_TTL_SECONDS)
        self._reservations[task_id] = request
        write_reservation_request(root, request)
        return request

    def _current_worker_identity(self) -> dict[str, Any] | None:
        root = self.settings.worker_root
        if root is None:
            return None
        identity = secure_read_json(
            root,
            root / "worker-identity.json",
            allowed_uids=self._spool_uids,
            max_bytes=1024,
        )
        if identity is None or set(identity) != {
            "worker_epoch",
            "pid",
            "heartbeat_at",
            "max_concurrency",
            "cpu_limit",
            "memory_limit_mb",
        }:
            return None
        epoch, pid, heartbeat = identity.get("worker_epoch"), identity.get("pid"), identity.get("heartbeat_at")
        if not isinstance(epoch, str) or len(epoch) < 32 or not epoch.startswith("epoch_"):
            return None
        if type(pid) is not int or pid <= 0 or not isinstance(heartbeat, str):
            return None
        if (
            type(identity["max_concurrency"]) is not int
            or not 1 <= identity["max_concurrency"] <= 3
            or type(identity["cpu_limit"]) is not int
            or identity["cpu_limit"] < 1
            or type(identity["memory_limit_mb"]) is not int
            or identity["memory_limit_mb"] < 1
        ):
            return None
        if identity["max_concurrency"] != self.settings.agent_max_concurrency:
            return None
        try:
            age = time.time() - parse_iso(heartbeat).timestamp()
        except (ValueError, OverflowError):
            return None
        if age < -5 or age > self.settings.worker_heartbeat_stale_seconds:
            return None
        try:
            os.kill(pid, 0)
        except PermissionError:
            pass
        except OSError:
            return None
        return identity

    def _verified_task_reservation(self, task: dict[str, Any]) -> VerifiedReservation | None:
        request = self._ensure_task_reservation(task)
        root = self.settings.worker_root
        if root is None:
            return None
        with reservation_guard(root):
            current = read_reservation_request(root, task["id"], allowed_uids=self._spool_uids)
            if current != request:
                return None
            identity = self._current_worker_identity()
            if identity is None:
                return None
            ack = read_reservation_ack(root, current, allowed_uids=self._spool_uids)
            return verify_reservation(current, ack, expected_worker_epoch=identity["worker_epoch"])

    def _claim_current_reservation(self, proof: VerifiedReservation) -> dict[str, Any] | None:
        """Recheck request, ACK, and worker epoch under the shared transition lock."""
        root = self.settings.worker_root
        if root is None:
            return None
        with reservation_guard(root):
            request = read_reservation_request(root, proof.task_id, allowed_uids=self._spool_uids)
            identity = self._current_worker_identity()
            if request is None or identity is None or identity["worker_epoch"] != proof.worker_epoch:
                return None
            ack = read_reservation_ack(root, request, allowed_uids=self._spool_uids)
            current = verify_reservation(request, ack, expected_worker_epoch=identity["worker_epoch"])
            if current != proof:
                return None
            return self.repository.claim_reserved(current)

    async def _release_stale_pending_reservations(self) -> None:
        for task_id in tuple(self._reservations):
            if task_id in self._claimed_reservations:
                continue
            row = self.repository.get_if_exists(task_id)
            if row is None or row["status"] != "queued" or row["cancel_requested"]:
                await self._release_task_reservation(task_id)

    async def _release_pending_reservations(self) -> None:
        for task_id in tuple(self._reservations):
            if task_id not in self._claimed_reservations:
                await self._release_task_reservation(task_id)

    async def _release_task_reservation(self, task_id: str) -> None:
        request = self._reservations.pop(task_id, None)
        if request is not None:
            self._write_reservation_release(request)

    def _write_reservation_release(self, request: dict[str, Any]) -> None:
        root = self.settings.worker_root
        if root is None:
            return
        try:
            write_reservation_request(root, request, state="release")
        except OSError:
            logger.info("Could not release worker memory reservation for %s", request.get("task_id"))

    async def _reservation_heartbeat(self, task_id: str) -> None:
        while not self._stop.is_set() and task_id in self._claimed_reservations:
            await asyncio.sleep(MAX_TTL_SECONDS / 3)
            request = self._reservations.get(task_id)
            if request is None or self._stop.is_set():
                return
            try:
                expires_at = parse_iso(request["expires_at"]).timestamp()
                if expires_at - time.time() <= MAX_TTL_SECONDS / 2:
                    if expires_at <= time.time():
                        task = self.repository.get_if_exists(task_id)
                        if task is None:
                            return
                        request = make_reservation_request(
                            task_id=task_id,
                            run_id=task["run_id"],
                            reservation_bytes=DEFAULT_RESERVATION_BYTES,
                            ttl_seconds=MAX_TTL_SECONDS,
                        )
                    else:
                        request = renew_reservation_request(request, ttl_seconds=MAX_TTL_SECONDS)
                    self._reservations[task_id] = request
                    write_reservation_request(self.settings.worker_root, request)  # type: ignore[arg-type]
            except (OSError, ValueError):
                logger.info("Worker memory reservation renewal is unavailable for %s", task_id)

    async def _stop_background(self) -> None:
        for task in (self._monitor_task, self._state_task):
            if task is not None:
                task.cancel()
        await asyncio.gather(
            *[task for task in (self._monitor_task, self._state_task) if task is not None],
            return_exceptions=True,
        )
        self._monitor_task = None
        self._state_task = None
        await self.events.stop_worker()

    def _acquire_lock(self) -> bool:
        self.settings.data_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        lock_path = self.settings.data_dir / "supervisor.lock"
        handle = open(lock_path, "a+", encoding="ascii")  # noqa: SIM115 - held for the process lifetime
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return False
        with suppress(OSError):
            os.chmod(lock_path, 0o600)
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

    def _reap_finished(self) -> None:
        for task_id, task in list(self._active.items()):
            if not task.done():
                continue
            self._active.pop(task_id, None)
            try:
                task.result()
            except Exception:  # noqa: BLE001 - supervisor must keep serving
                logger.exception("Agent task worker crashed: %s", task_id)

    async def _shutdown_active(self) -> None:
        self._stop.set()
        if not self._active:
            return
        logger.info("Stopping %d active agent task(s)", len(self._active))
        try:
            await asyncio.wait_for(
                asyncio.gather(*list(self._active.values()), return_exceptions=True),
                timeout=self.settings.agent_cancel_grace_seconds + 15,
            )
        except asyncio.TimeoutError:
            for task in self._active.values():
                task.cancel()
            await asyncio.gather(*self._active.values(), return_exceptions=True)

    # ------------------------------------------------------------------ recovery

    async def _recover(self) -> None:
        if self.settings.worker_isolated:
            await self._recover_worker()
        else:
            await self._recover_direct()
        for row in self.repository.list_started_event_backlog():
            self.publisher.emit_started(row)
        for row in self.repository.list_terminal_event_backlog():
            self.publisher.emit_terminal(row)

    async def _recover_direct(self) -> None:
        for row in self.repository.list_unfinished():
            task_id = row["id"]
            pgid = row.get("pgid")
            if pgid and self._looks_like_our_process(int(pgid)):
                try:
                    os.killpg(int(pgid), signal.SIGTERM)
                    await asyncio.sleep(0.2)
                    os.killpg(int(pgid), signal.SIGKILL)
                except (ProcessLookupError, OSError):
                    pass
            elif pgid:
                logger.warning("Skipping orphan kill for unknown process group %s", pgid)
            cancelled = bool(row.get("cancel_requested"))
            status = "cancelled" if cancelled else "interrupted"
            stop_reason = "cancelled" if cancelled else "supervisor_restart"
            metrics = self._stored_metrics(row)
            metrics["interrupted_by"] = None if cancelled else "supervisor_restart"
            finished_at = isoformat(utcnow())
            metrics["finished_at"] = finished_at
            metrics["stop_reason"] = stop_reason
            metrics["exit_code"] = None
            metrics["quota_before"] = normalize_snapshot(
                metrics.get("quota_before"),
                provider=row["provider"],
                subscription=row.get("subscription"),
                default_status="not_measured",
            )
            metrics["quota_after"] = unknown_snapshot(
                provider=row["provider"],
                subscription=row.get("subscription"),
                status=stop_reason,
            )
            metrics["unknown_metrics"] = sorted(
                set(metrics.get("unknown_metrics", [])) | {"exit_code", "session_tokens", "quota_after"}
            )
            summary = (
                read_tail(Path(row["stdout_path"]), self.settings.agent_log_tail_bytes)
                if row.get("stdout_path")
                else ""
            )
            finished = self.repository.finish(
                task_id,
                status=status,
                finished_at=finished_at,
                exit_code=None,
                stop_reason=stop_reason,
                result_available=bool(summary),
                result_summary=summary or None,
                metrics=metrics,
                error=None if cancelled else "supervisor restarted while task was active",
            )
            self.publisher.emit_terminal(finished)
            logger.warning("Recovered active task as %s: %s", status, task_id)

    async def _recover_worker(self) -> None:
        for row in self.repository.list_unfinished():
            task_id = row["id"]
            task_dir = self._trusted_task_dir(task_id)
            deferred = self._spool_json(task_dir / "status.json")
            if (
                deferred is not None
                and deferred.get("state") == "deferred"
                and deferred.get("stop_reason") in {"reservation_lost", "worker_memory_pressure"}
                and not (task_dir / "started.json").exists()
                and row.get("started_at") is None
                and not row.get("started_event_emitted")
                and self.repository.defer_reserved_start(task_id, row["run_id"])
            ):
                request = read_reservation_request(
                    self.settings.worker_root,  # type: ignore[arg-type]
                    task_id,
                    allowed_uids=self._spool_uids,
                )
                if request is not None:
                    self._write_reservation_release(request)
                for filename in (
                    "launch.json",
                    "claimed",
                    "started.json",
                    "status.json",
                    "progress.json",
                    "stdout.log",
                    "stderr.log",
                    "heartbeat",
                    "cancel",
                ):
                    with suppress(OSError):
                        (task_dir / filename).unlink()
                continue
            # Recovery reconstructs the spec from control-owned SQLite data.
            # launch.json is group-writable and must never be trusted here.
            spec = self._spec_from_row(row, task_dir)
            try:
                validate_spec_paths(spec, self.settings.worker_root, require_argv=False)  # type: ignore[arg-type]
            except Exception as exc:  # noqa: BLE001
                logger.warning("Rejecting untrusted recovery paths for %s: %s", task_id, exc)
                await self._finish_without_process(
                    row, status="interrupted", stop_reason="invalid_spec", error="worker spec paths are invalid"
                )
                continue
            status = self._spool_json(task_dir / "status.json")
            if status is not None:
                await self._finalize_worker(row, spec, status)
                continue
            started = self._spool_json(task_dir / "started.json")
            heartbeat = self._read_heartbeat(task_dir / "heartbeat")
            started_ts = None
            if started and started.get("started_at"):
                with suppress(ValueError):
                    started_ts = parse_iso(str(started["started_at"])).timestamp()
            heartbeat_ts = heartbeat if heartbeat is not None else started_ts
            if (
                started is not None
                and heartbeat_ts is not None
                and time.time() - heartbeat_ts <= self.settings.worker_heartbeat_stale_seconds
            ):
                monitor = asyncio.create_task(
                    self._monitor_worker_job(row, spec, started), name=f"agent-worker-{task_id}"
                )
                self._active[task_id] = monitor
                logger.info("Reattached to running worker task %s", task_id)
                continue
            write_cancel(self.settings.worker_root, task_dir, "worker_shutdown")  # type: ignore[arg-type]
            await self._finish_without_process(
                row, status="interrupted", stop_reason="worker_lost", error="worker state is unknown"
            )
            logger.warning("Recovered worker task as interrupted: %s", task_id)

    def _trusted_task_dir(self, task_id: str) -> Path:
        root = self.settings.worker_root
        if root is None:
            raise RuntimeError("worker mode requires JARVIS_WORKER_ROOT")
        return worker_task_dir(root, task_id)

    def _spool_json(self, path: Path) -> dict[str, Any] | None:
        root = self.settings.worker_root
        if root is None:
            return None
        return secure_read_json(root, path, allowed_uids=self._spool_uids, max_bytes=1024 * 1024)

    def _read_heartbeat(self, path: Path) -> float | None:
        root = self.settings.worker_root
        if root is None:
            return None
        text = secure_read_text(root, path, allowed_uids=self._spool_uids, max_bytes=4096)
        if text is None:
            return None
        text = text.strip()
        if not text:
            return None
        with suppress(ValueError):
            return parse_iso(text).timestamp()
        return None

    def _spec_from_row(self, row: dict[str, Any], task_dir: Path) -> dict[str, Any]:
        root = self.settings.worker_root
        root = root.resolve() if root is not None else task_dir.resolve()
        task_dir = task_dir.resolve()

        def trusted_artifact(key: str, name: str) -> str:
            value = row.get(key)
            if isinstance(value, str) and value:
                candidate = Path(value)
                try:
                    os.path.abspath(candidate).startswith(os.path.abspath(task_dir) + os.sep)
                except (OSError, ValueError):
                    pass
                else:
                    if candidate.parent.resolve() == task_dir:
                        return str(candidate)
            return str(task_dir / name)

        workdir = row.get("workdir")
        if not isinstance(workdir, str) or not workdir:
            workdir = str(task_dir)
        else:
            try:
                Path(workdir).resolve().relative_to(root)
            except (OSError, ValueError):
                workdir = str(task_dir)

        return {
            "task_id": row["id"],
            "run_id": row["run_id"],
            "provider": row.get("provider"),
            "subscription": row.get("subscription"),
            "model": row.get("model"),
            "task_dir": str(task_dir),
            "cwd": workdir,
            "stdout_path": trusted_artifact("stdout_path", "stdout.log"),
            "stderr_path": trusted_artifact("stderr_path", "stderr.log"),
            "session_export_path": str(task_dir / "session.json"),
            "cancel_path": str(task_dir / "cancel"),
            "heartbeat_path": str(task_dir / "heartbeat"),
            "started_path": str(task_dir / "started.json"),
            "status_path": str(task_dir / "status.json"),
            "spec_path": str(task_dir / "launch.json"),
            "timeout_seconds": max(1, int(row.get("timeout_seconds") or 1)),
        }

    def _looks_like_our_process(self, pgid: int) -> bool:
        try:
            cmdline = Path(f"/proc/{pgid}/cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8", "replace")
        except OSError:
            return False
        return "opencode" in cmdline or Path(self.adapter.binary).name in cmdline

    @staticmethod
    def _stored_metrics(row: dict[str, Any]) -> dict[str, Any]:
        try:
            return json.loads(row.get("metrics_json") or "{}")
        except ValueError:
            return {}

    # -------------------------------------------------------------------- runtime

    async def _monitor_loop(self) -> None:
        while not self._stop.is_set():
            activity = None
            try:
                mode = self.maintenance.status()["mode"]
                if mode in {"health_only", "error"} or (mode == "draining" and not self._active):
                    return
                activity = await asyncio.to_thread(
                    self.maintenance.start_background_activity, "monitor", allow_draining=True
                )
                total_rss = 0
                for tracker in list(self._trackers.values()):
                    sample = tracker.observe()
                    total_rss += sample.rss_bytes
                self._memory_violation = total_rss > self.governor.memory_limit_bytes and bool(self._trackers)
                if self._memory_violation:
                    logger.error(
                        "Agent memory limit exceeded: %s > %s bytes",
                        total_rss,
                        self.governor.memory_limit_bytes,
                    )
                if not self._trackers:
                    self._memory_violation = False
            except Exception:  # noqa: BLE001 - monitoring must keep running
                logger.exception("Agent resource monitor failed")
            finally:
                if activity is not None:
                    await asyncio.to_thread(self.maintenance.finish_worker_activity, activity)
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._stop.wait(), timeout=1.0)

    async def _state_loop(self) -> None:
        while not self._stop.is_set():
            activity = None
            try:
                activity = await asyncio.to_thread(self.maintenance.start_background_activity, "executor_state")
                await self._update_executor_state()
            except (MaintenanceError, MaintenanceFenced):
                return
            except Exception:  # noqa: BLE001 - catalog refresh must not kill the supervisor
                logger.exception("Unable to refresh executor state")
            finally:
                if activity is not None:
                    await asyncio.to_thread(self.maintenance.finish_worker_activity, activity)
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._stop.wait(), timeout=10.0)

    async def _update_executor_state(self) -> None:
        version, available, error = await asyncio.to_thread(self.adapter.version)
        details = self.adapter.describe()
        details["available_models"] = self._available_models
        details["available_models_provenance"] = "control_process"
        if error:
            details["error"] = error
        self.repository.set_executor_state(
            name="opencode",
            version=version,
            available=available,
            details=details,
        )
        # Model enumeration can be slow or network-bound; do not hide the
        # executor's basic availability while it runs.
        if time.monotonic() - self._last_models_update > 60:
            self._available_models = await asyncio.to_thread(self.adapter.available_models)
            self._last_models_update = time.monotonic()
            details["available_models"] = self._available_models
            details["available_models_provenance"] = "control_process"
            self.repository.set_executor_state(
                name="opencode",
                version=version,
                available=available,
                details=details,
            )

    async def _run_task(self, task: dict[str, Any]) -> None:
        if self.settings.worker_isolated:
            await self._run_worker_task(task)
            return
        if task.get("executor") == antigravity.EXECUTOR:
            await self._finish_without_process(task, status="failed", stop_reason="executor_requires_isolation")
            return
        task_id = task["id"]
        stdout_handle = None
        stderr_handle = None
        tracker: ProcessTracker | None = None
        process: subprocess.Popen[bytes] | None = None
        pgid = 0
        reason = "unknown"
        timed_out = False
        active_started = time.monotonic()
        started_at: str | None = None
        workdir: Path | None = None
        session_id: str | None = None
        artifact_dir = safe_child_path(self.settings.resolved_artifacts_root, task_id)
        stdout_path = artifact_dir / "stdout.log"
        stderr_path = artifact_dir / "stderr.log"
        session_export_path = artifact_dir / "session.json"
        tmpdir = artifact_dir / "tmp"
        try:
            artifact_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            tmpdir.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.repository.update_paths(
                task_id,
                artifact_dir=str(artifact_dir),
                stdout_path=str(stdout_path),
                stderr_path=str(stderr_path),
            )
            for path in (stdout_path, stderr_path):
                path.touch(mode=0o600, exist_ok=True)
                os.chmod(path, 0o600)

            if task["cancel_requested"]:
                await self._finish_without_process(task, status="cancelled", stop_reason="cancelled")
                return
            if self._stop.is_set():
                await self._finish_without_process(task, status="interrupted", stop_reason="supervisor_shutdown")
                return

            try:
                project_path = resolve_project(self.settings, task["project"])
                workdir, actual_branch, actual_base_sha = await asyncio.to_thread(
                    self.worktrees.prepare,
                    task_id=task_id,
                    project_path=project_path,
                    branch=task.get("branch"),
                    worktree_label=task.get("worktree"),
                    base_sha=task.get("base_sha"),
                )
                self.repository.set_git_context(task_id, branch=actual_branch, base_sha=actual_base_sha)
            except Exception as exc:  # noqa: BLE001
                await self._finish_without_process(
                    task,
                    status="failed",
                    stop_reason="worktree_error",
                    error=str(exc)[:1000],
                )
                return

            launch = self.adapter.build_launch(task=task, workdir=workdir, tmpdir=tmpdir)
            stdout_handle = open(stdout_path, "wb")  # noqa: SIM115 - closed in finally
            stderr_handle = open(stderr_path, "wb")  # noqa: SIM115 - closed in finally
            try:
                process = subprocess.Popen(
                    launch.argv,
                    cwd=launch.cwd,
                    env=launch.env,
                    stdin=subprocess.DEVNULL,
                    stdout=stdout_handle,
                    stderr=stderr_handle,
                    start_new_session=True,
                    close_fds=True,
                )
            except (OSError, ValueError) as exc:
                await self._finish_without_process(
                    task,
                    status="failed",
                    stop_reason="start_failed",
                    error=str(exc)[:1000],
                )
                return
            pgid = process.pid
            with suppress(OSError):
                pgid = os.getpgid(process.pid)
            self.governor.apply_affinity(process.pid)
            started_at = isoformat(utcnow())
            # Persist PID/PGID immediately after spawn so a supervisor crash
            # cannot leave an unowned process that recovery cannot identify.
            self.repository.mark_running(
                task_id,
                workdir=str(workdir),
                session_id=None,
                pid=process.pid,
                pgid=pgid,
                started_at=started_at,
            )
            tracker = ProcessTracker(process.pid)
            self._trackers[task_id] = tracker
            tracker.observe()
            session_id = await self._wait_for_session(stdout_path, process)
            if session_id:
                self.repository.set_session_id(task_id, session_id)
            running = self.repository.get(task_id)
            self.publisher.emit_started(running)
            tracker.observe()
            deadline = active_started + int(task["timeout_seconds"])
            last_heartbeat = 0.0
            last_metrics = 0.0
            cancelled = False
            while True:
                now = time.monotonic()
                if self._stop.is_set():
                    reason = "supervisor_shutdown"
                    break
                if self._memory_violation:
                    reason = "memory_limit"
                    break
                if now >= deadline:
                    timed_out = True
                    reason = "timeout"
                    break
                fresh = self.repository.get(task_id)
                if fresh["cancel_requested"]:
                    cancelled = True
                    reason = "cancelled"
                    break
                if process.poll() is not None:
                    reason = "exit"
                    break
                if now - last_heartbeat >= self.settings.agent_heartbeat_seconds:
                    self.repository.heartbeat(task_id)
                    last_heartbeat = now
                if now - last_metrics >= 2:
                    snapshot = tracker.metrics(active_seconds=now - active_started)
                    self.repository.update_metrics(
                        task_id,
                        {
                            "duration_ms": int((now - active_started) * 1000),
                            "resource_usage": snapshot,
                            "unknown_metrics": ["tokens", "limits", "requests"],
                        },
                    )
                    last_metrics = now
                await asyncio.sleep(min(self.settings.supervisor_poll_seconds, 0.5))

            if process.poll() is None:
                await self._terminate(process, pgid)
            else:
                self.governor.terminate_group(pgid, signal.SIGKILL)
            exit_code = process.returncode
            if cancelled:
                status, stop_reason = "cancelled", "cancelled"
            elif reason == "supervisor_shutdown":
                status, stop_reason = "interrupted", "supervisor_shutdown"
            elif timed_out:
                status, stop_reason = "failed", "timeout"
            elif reason == "memory_limit":
                status, stop_reason = "failed", "memory_limit"
            elif exit_code == 0:
                status, stop_reason = "completed", "exit_0"
            else:
                status, stop_reason = "failed", "exit_nonzero"

            parsed = parse_jsonl_stdout(stdout_path)
            session_id = parsed.session_id or session_id
            summary = parsed.summary or read_tail(stdout_path, self.settings.agent_log_tail_bytes)
            if status != "completed" and not summary:
                summary = read_tail(stderr_path, self.settings.agent_log_tail_bytes)
            export_info: dict[str, Any] | None = None
            if session_id and self.settings.agent_export_session and status in {"completed", "failed"}:
                exported = await asyncio.to_thread(
                    self.adapter.export_session,
                    session_id=session_id,
                    workdir=workdir,
                    output=session_export_path,
                )
                if exported:
                    with suppress(OSError):
                        os.chmod(session_export_path, 0o600)
                    export_info = self.adapter.session_export_info(session_export_path)
            finished_at = isoformat(utcnow())
            active_seconds = time.monotonic() - active_started
            resource_usage = tracker.metrics(active_seconds=active_seconds)
            resource_usage["disk_bytes"] = disk_usage(workdir)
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
                if export_info.get("session_id"):
                    session_id = export_info["session_id"]
                if actual_model and actual_model != task["model"]:
                    logger.warning(
                        "OpenCode used %s for requested model %s on task %s",
                        actual_model,
                        task["model"],
                        task_id,
                    )
            unknown = [key for key, value in usage.items() if value is None]
            metrics = {
                "task_id": task_id,
                "run_id": task["run_id"],
                "provider": task["provider"],
                "subscription": task["subscription"],
                "model": task["model"],
                "requested_reasoning": task.get("reasoning"),
                "actual_reasoning": actual_reasoning,
                "requested_model": task["model"],
                "actual_model": actual_model,
                "model_mismatch": bool(actual_model and actual_model != task["model"]),
                "session_id": session_id,
                "started_at": started_at,
                "finished_at": finished_at,
                "duration_ms": int(active_seconds * 1000),
                "active_seconds": round(active_seconds, 3),
                "usage": usage,
                "resource_usage": resource_usage,
                "exit_code": exit_code,
                "stop_reason": stop_reason,
                "provider_stop_reason": parsed.provider_stop_reason,
                "limits_before": None,
                "limits_after": None,
                "quota_before": unknown_snapshot(
                    provider=task["provider"],
                    subscription=task["subscription"],
                    status="not_measured",
                ),
                "quota_after": unknown_snapshot(
                    provider=task["provider"],
                    subscription=task["subscription"],
                    status=stop_reason,
                ),
                "limit_reset_at": None,
                "retries": max(0, int(task.get("attempts", 1)) - 1),
                "attempts": int(task.get("attempts", 1)),
                "unknown_metrics": sorted(
                    unknown + ["limits", "actual_reasoning"] + ([] if actual_model else ["actual_model"])
                ),
            }
            if export_info:
                metrics["provider_outcome"] = export_info.get("outcome")
                metrics["session_message_count"] = export_info.get("message_count")
            if parsed.errors:
                metrics["provider_errors"] = parsed.errors
            finished = self.repository.finish(
                task_id,
                status=status,
                finished_at=finished_at,
                exit_code=exit_code,
                stop_reason=stop_reason,
                result_available=bool(summary),
                result_summary=summary[: self.settings.agent_log_tail_bytes],
                metrics=metrics,
                artifact_dir=str(artifact_dir),
                stdout_path=str(stdout_path),
                stderr_path=str(stderr_path),
                session_export_path=str(session_export_path) if session_export_path.exists() else None,
                error=None if status == "completed" else (parsed.errors[0] if parsed.errors else None),
                session_id=session_id,
            )
            self.publisher.emit_terminal(finished)
        except asyncio.CancelledError:
            if process is not None and process.poll() is None:
                await self._terminate(process, pgid)
            raise
        except Exception as exc:  # noqa: BLE001 - always persist a terminal state
            if process is not None and process.poll() is None:
                await self._terminate(process, pgid)
            logger.exception("Agent task crashed in supervisor: %s", task_id)
            finished_at = isoformat(utcnow())
            await self._finish_without_process(
                task,
                status="failed",
                stop_reason="supervisor_error",
                error=str(exc)[:1000],
            )
            logger.info("Recorded supervisor_error for %s at %s", task_id, finished_at)
        finally:
            self._trackers.pop(task_id, None)
            if not self._trackers:
                self._memory_violation = False
            if stdout_handle is not None:
                stdout_handle.close()
            if stderr_handle is not None:
                stderr_handle.close()

    def _pooled_task_stopped(self, lease: dict[str, Any]) -> bool:
        task_id, run_id, slot = (lease.get(key) for key in ("task_id", "run_id", "slot"))
        if not isinstance(task_id, str):
            return False
        task = self.repository.get_if_exists(task_id)
        if (
            task is None
            or task["executor"] != antigravity.EXECUTOR
            or task["status"] not in TERMINAL_STATUSES
            or task["run_id"] != run_id
            or task.get("workdir") != slot
            or task.get("project_path") != lease.get("project")
        ):
            return False
        status = self._spool_json(self._trusted_task_dir(task_id) / "status.json")
        return (
            status is not None
            and status.get("state") in TERMINAL_STATUSES
            and status.get("pool_release")
            == {"task_id": task_id, "run_id": run_id, "workdir": slot, "proof": AGY_POOL_RELEASE_PROOF}
        )

    def _record_pool_archive(self, lease: dict[str, Any], archive: str) -> None:
        self.repository.archive_worktree(lease["task_id"], lease["run_id"], lease["slot"], archive)

    async def _run_worker_task(self, task: dict[str, Any]) -> None:
        task_id = task["id"]
        task_dir = worker_task_dir(self.settings.worker_root, task_id)  # type: ignore[arg-type]
        ensure_shared_dir(task_dir, self.settings.executor_group)
        spec_path = task_dir / "launch.json"
        started_path = task_dir / "started.json"
        status_path = task_dir / "status.json"
        workdir: Path | None = None
        spec: dict[str, Any] | None = None
        try:
            if task["cancel_requested"]:
                await self._finish_without_process(task, status="cancelled", stop_reason="cancelled")
                return
            try:
                project_path = resolve_project(self.settings, task["project"])
                retry_worktree = (
                    task.get("workdir")
                    if not task.get("started_at")
                    and not task.get("started_event_emitted")
                    and not task.get("artifact_dir")
                    else None
                )
                if self.antigravity_pool is not None and task["executor"] == antigravity.EXECUTOR:
                    workdir, actual_branch, actual_base_sha = await asyncio.to_thread(
                        self.antigravity_pool.prepare, task, project_path, retry_worktree=retry_worktree
                    )
                else:
                    workdir, actual_branch, actual_base_sha = await asyncio.to_thread(
                        self.worktrees.prepare,
                        task_id=task_id,
                        project_path=project_path,
                        branch=task.get("branch"),
                        worktree_label=task.get("worktree"),
                        base_sha=task.get("base_sha"),
                        run_id=task["run_id"],
                        retry_worktree=retry_worktree,
                    )
                # Persist the private worktree association before publishing
                # launch.json: the worker may defer as soon as it sees the spec.
                self.repository.set_git_context(
                    task_id, branch=actual_branch, base_sha=actual_base_sha, workdir=str(workdir)
                )
            except Exception as exc:  # noqa: BLE001
                await self._finish_without_process(
                    task, status="failed", stop_reason="worktree_error", error=str(exc)[:1000]
                )
                return
            if task.get("executor") == antigravity.EXECUTOR:
                if not self.settings.antigravity_binary:
                    await self._finish_without_process(task, status="failed", stop_reason="executor_disabled")
                    return
                launch = antigravity.build_launch(self.settings.antigravity_binary, task, workdir)
            else:
                launch = self.adapter.build_launch(task=task, workdir=workdir, tmpdir=task_dir / "tmp")
            if task["executor"] == antigravity.EXECUTOR:
                task = {**task, "expected_result": self._stored_metrics(task).get("expected_result", "auto")}
            spec = build_spec(
                task=task,
                argv=launch.argv,
                cwd=workdir,
                task_dir=task_dir,
                timeout_seconds=int(task["timeout_seconds"]),
            )
            atomic_write_json(spec_path, spec, root=self.settings.worker_root)
            self.repository.update_paths(
                task_id,
                artifact_dir=str(task_dir),
                stdout_path=spec["stdout_path"],
                stderr_path=spec["stderr_path"],
                workdir=str(workdir),
            )
            start_deadline = time.monotonic() + self.settings.worker_start_timeout_seconds
            while time.monotonic() < start_deadline:
                status = self._spool_json(status_path)
                if status is not None:
                    if status.get("state") == "deferred":
                        if (
                            status.get("stop_reason") in {"reservation_lost", "worker_memory_pressure"}
                            and not started_path.exists()
                            and self.repository.defer_reserved_start(task_id, task["run_id"])
                        ):
                            for filename in (
                                "launch.json",
                                "claimed",
                                "started.json",
                                "status.json",
                                "progress.json",
                                "stdout.log",
                                "stderr.log",
                                "heartbeat",
                                "cancel",
                            ):
                                with suppress(OSError):
                                    (task_dir / filename).unlink()
                            return
                        fresh = self.repository.get(task_id)
                        if fresh["cancel_requested"]:
                            await self._finish_without_process(task, status="cancelled", stop_reason="cancelled")
                        else:
                            await self._finish_without_process(
                                task,
                                status="interrupted",
                                stop_reason="reservation_state_changed",
                                error="memory admission could not safely defer this claim",
                            )
                        return
                    await self._finalize_worker(task, spec, status)
                    return
                started = self._spool_json(started_path)
                if started is not None:
                    await self._monitor_worker_job(task, spec, started)
                    return
                if self._stop.is_set():
                    write_cancel(self.settings.worker_root, task_dir, "worker_shutdown")
                    with suppress(OSError):
                        spec_path.unlink()
                    await self._finish_without_process(task, status="interrupted", stop_reason="worker_shutdown")
                    return
                fresh = self.repository.get(task_id)
                if fresh["cancel_requested"]:
                    write_cancel(self.settings.worker_root, task_dir, "cancelled")
                    with suppress(OSError):
                        spec_path.unlink()
                    await self._finish_without_process(task, status="cancelled", stop_reason="cancelled")
                    return
                await asyncio.sleep(self.settings.worker_poll_seconds)
            write_cancel(self.settings.worker_root, task_dir, "worker_shutdown")
            with suppress(OSError):
                spec_path.unlink()
            await self._finish_without_process(
                task, status="failed", stop_reason="worker_unavailable", error="executor worker did not start"
            )
        except asyncio.CancelledError:
            if spec is not None:
                write_cancel(self.settings.worker_root, task_dir, "worker_shutdown")
            raise
        except Exception as exc:  # noqa: BLE001
            logger.exception("Worker task setup failed: %s", task_id)
            if spec is not None:
                write_cancel(self.settings.worker_root, task_dir, "worker_shutdown")
            await self._finish_without_process(
                task, status="failed", stop_reason="worker_setup_error", error=str(exc)[:1000]
            )

    async def _monitor_worker_job(
        self,
        task: dict[str, Any],
        spec: dict[str, Any],
        started: dict[str, Any],
    ) -> None:
        task_id = task["id"]
        task_dir = Path(spec["task_dir"])
        status_path = Path(spec["status_path"])
        heartbeat_path = Path(spec["heartbeat_path"])
        started_at = started.get("started_at") or isoformat(utcnow())
        pid = int(started.get("pid") or 0)
        pgid = int(started.get("pgid") or 0)
        session_id = started.get("session_id")
        quota_before = started.get("quota_before")
        if quota_before is not None:
            self.repository.record_quota_before(
                task_id,
                quota_before,
                started.get("provider_quota") if task["executor"] == antigravity.EXECUTOR else None,
            )
        running = self.repository.mark_running(
            task_id,
            workdir=spec["cwd"],
            session_id=session_id,
            pid=pid,
            pgid=pgid,
            started_at=started_at,
        )
        self.publisher.emit_started(running)
        deadline = parse_iso(started_at).timestamp() + int(task["timeout_seconds"])
        pending_reason: str | None = None
        pending_since: float | None = None
        last_heartbeat = 0.0
        while True:
            status = self._spool_json(status_path)
            if status is not None:
                await self._finalize_worker(task, spec, status)
                return
            now = time.monotonic()
            if pending_reason is None:
                if self._stop.is_set():
                    pending_reason = "worker_shutdown"
                elif self._memory_violation:
                    pending_reason = "memory_limit"
                elif time.time() >= deadline:
                    pending_reason = "timeout"
                else:
                    fresh = self.repository.get(task_id)
                    if fresh["cancel_requested"]:
                        pending_reason = "cancelled"
                if pending_reason is not None:
                    write_cancel(self.settings.worker_root, task_dir, pending_reason)
                    pending_since = now
            if (
                pending_reason is not None
                and pending_since is not None
                and (now - pending_since >= self.settings.agent_cancel_grace_seconds)
            ):
                fallback_status = {
                    "worker_shutdown": "interrupted",
                    "memory_limit": "failed",
                    "timeout": "failed",
                    "cancelled": "cancelled",
                    "worker_lost": "interrupted",
                }[pending_reason]
                await self._finalize_worker(
                    task,
                    spec,
                    {
                        "state": fallback_status,
                        "stop_reason": pending_reason,
                        "started_at": started_at,
                        "finished_at": isoformat(utcnow()),
                        "summary": f"worker did not acknowledge {pending_reason}",
                        "exit_code": None,
                    },
                )
                return
            if now - last_heartbeat >= self.settings.agent_heartbeat_seconds:
                self.repository.heartbeat(task_id)
                last_heartbeat = now
                heartbeat = self._read_heartbeat(heartbeat_path)
                heartbeat_ts = heartbeat
                if heartbeat_ts is None:
                    with suppress(ValueError):
                        heartbeat_ts = parse_iso(started_at).timestamp()
                if (
                    heartbeat_ts is not None
                    and time.time() - heartbeat_ts > self.settings.worker_heartbeat_stale_seconds
                    and pending_reason is None
                ):
                    pending_reason = "worker_lost"
                    write_cancel(self.settings.worker_root, task_dir, "worker_shutdown")
                    pending_since = now
            await asyncio.sleep(self.settings.worker_poll_seconds)

    async def _finalize_worker(self, task: dict[str, Any], spec: dict[str, Any], status: dict[str, Any]) -> None:
        task_id = task["id"]
        state = status.get("state")
        if state not in {"completed", "failed", "cancelled", "interrupted"}:
            state = "interrupted"
        started_at = status.get("started_at") or task.get("started_at")
        finished_at = status.get("finished_at") or isoformat(utcnow())
        usage = {
            "input_tokens": None,
            "output_tokens": None,
            "cache_read_tokens": None,
            "cache_write_tokens": None,
            "reasoning_tokens": None,
            "requests": None,
            "steps": None,
            "cost_usd": None,
        }
        usage.update({key: value for key, value in (status.get("usage") or {}).items() if key in usage})
        resources = {
            "cpu_peak_percent": None,
            "ram_peak_bytes": None,
            "disk_bytes": None,
            "active_seconds": None,
        }
        resources.update(
            {key: value for key, value in (status.get("resource_usage") or {}).items() if key in resources}
        )
        unknown = [key for key, value in usage.items() if value is None]
        limits_before = status.get("limits_before")
        limits_after = status.get("limits_after")
        stored_metrics = self._stored_metrics(self.repository.get(task_id))
        stop_reason = status.get("stop_reason") or state
        outcome = antigravity.normalize_outcome(status.get("provider_outcome"))
        if task["executor"] == antigravity.EXECUTOR and state == "completed":
            failure = antigravity.expected_result_failure(stored_metrics.get("expected_result", "auto"), outcome)
            if failure:
                state, stop_reason = "failed", failure
        quota_before_value = status.get("quota_before") or stored_metrics.get("quota_before")
        if quota_before_value is None and isinstance(limits_before, dict):
            quota_before_value = snapshot_from_limits(
                limits_before,
                provider=task["provider"],
                subscription=task["subscription"],
                measured_at=None,
                status="observed",
            )
        quota_before = normalize_snapshot(
            quota_before_value,
            provider=task["provider"],
            subscription=task["subscription"],
            default_status="not_measured",
        )
        quota_after_value = status.get("quota_after")
        if quota_after_value is None and isinstance(limits_after, dict):
            quota_after_value = snapshot_from_limits(
                limits_after,
                provider=task["provider"],
                subscription=task["subscription"],
                measured_at=None,
                status="observed",
            )
        quota_after = normalize_snapshot(
            quota_after_value,
            provider=task["provider"],
            subscription=task["subscription"],
            default_status=state,
        )
        if limits_before is None and limits_after is None:
            unknown.append("limits")
        if not status.get("actual_reasoning"):
            unknown.append("actual_reasoning")
        if not status.get("actual_model"):
            unknown.append("actual_model")
        metrics = {
            "task_id": task_id,
            "run_id": task["run_id"],
            "provider": task["provider"],
            "subscription": task["subscription"],
            "model": task["model"],
            "requested_reasoning": task.get("reasoning"),
            "actual_reasoning": status.get("actual_reasoning"),
            "requested_model": task["model"],
            "actual_model": status.get("actual_model"),
            "model_mismatch": bool(status.get("actual_model") and status["actual_model"] != task["model"]),
            "session_id": status.get("session_id") or task.get("session_id"),
            "started_at": started_at,
            "finished_at": finished_at,
            "duration_ms": status.get("duration_ms"),
            "active_seconds": status.get("active_seconds"),
            "usage": usage,
            "resource_usage": resources,
            "exit_code": status.get("exit_code"),
            "stop_reason": stop_reason,
            "provider_stop_reason": status.get("provider_stop_reason"),
            "limits_before": limits_before,
            "limits_after": limits_after,
            "quota_before": quota_before,
            "quota_after": quota_after,
            "limit_reset_at": None,
            "retries": max(0, int(task.get("attempts", 1)) - 1),
            "attempts": int(task.get("attempts", 1)),
            "unknown_metrics": sorted(set(unknown)),
        }
        if task["executor"] == antigravity.EXECUTOR:
            metrics["provider_quota"] = (
                status.get("provider_quota") or stored_metrics.get("provider_quota") or {"before": None, "after": None}
            )
            if outcome is not None:
                metrics["provider_outcome"] = outcome
        summary = status.get("summary") or status.get("error") or stop_reason
        session_export = status.get("session_export_path")
        session_export_path = None
        if isinstance(session_export, str) and session_export:
            candidate = Path(session_export)
            if secure_is_regular(
                self.settings.worker_root,  # type: ignore[arg-type]
                candidate,
                allowed_uids=self._spool_uids,
            ):
                session_export_path = candidate
        finished = self.repository.finish(
            task_id,
            status=state,
            started_at=started_at,
            finished_at=finished_at,
            exit_code=status.get("exit_code"),
            stop_reason=stop_reason,
            result_available=bool(summary),
            result_summary=str(summary)[: self.settings.agent_log_tail_bytes],
            metrics=metrics,
            artifact_dir=spec["task_dir"],
            stdout_path=spec["stdout_path"],
            stderr_path=spec["stderr_path"],
            session_export_path=str(session_export_path) if session_export_path else None,
            error=status.get("error"),
            session_id=status.get("session_id"),
        )
        if not finished["started_event_emitted"] and finished["started_at"]:
            self.publisher.emit_started(finished)
        self.publisher.emit_terminal(finished)

    async def _wait_for_session(self, stdout_path: Path, process: subprocess.Popen[bytes]) -> str | None:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            session = read_session_id(stdout_path)
            if session:
                return session
            if process.poll() is not None:
                return read_session_id(stdout_path)
            await asyncio.sleep(0.2)
        return None

    async def _terminate(self, process: subprocess.Popen[bytes], pgid: int) -> None:
        if process.poll() is None:
            self.governor.terminate_group(pgid, signal.SIGTERM)
            try:
                await asyncio.to_thread(process.wait, self.settings.agent_cancel_grace_seconds)
            except subprocess.TimeoutExpired:
                self.governor.terminate_group(pgid, signal.SIGKILL)
                with suppress(subprocess.TimeoutExpired):
                    await asyncio.to_thread(process.wait, 5)
        # Clean up any grandchildren that outlived the leader.
        self.governor.terminate_group(pgid, signal.SIGKILL)

    async def _finish_without_process(
        self,
        task: dict[str, Any],
        *,
        status: str,
        stop_reason: str,
        error: str | None = None,
    ) -> None:
        finished_at = isoformat(utcnow())
        active_seconds = 0.0
        stored_metrics = self._stored_metrics(self.repository.get(task["id"]))
        quota_before = normalize_snapshot(
            stored_metrics.get("quota_before"),
            provider=task["provider"],
            subscription=task["subscription"],
            default_status="not_measured",
        )
        quota_after = normalize_snapshot(
            stored_metrics.get("quota_after"),
            provider=task["provider"],
            subscription=task["subscription"],
            default_status=stop_reason,
        )
        metrics = {
            "task_id": task["id"],
            "run_id": task["run_id"],
            "provider": task["provider"],
            "subscription": task["subscription"],
            "model": task["model"],
            "requested_reasoning": task.get("reasoning"),
            "actual_reasoning": None,
            "session_id": task.get("session_id"),
            "started_at": task.get("started_at"),
            "finished_at": finished_at,
            "duration_ms": 0,
            "active_seconds": active_seconds,
            "usage": {
                "input_tokens": None,
                "output_tokens": None,
                "cache_read_tokens": None,
                "cache_write_tokens": None,
                "reasoning_tokens": None,
                "requests": None,
                "steps": None,
                "cost_usd": None,
            },
            "resource_usage": {
                "cpu_peak_percent": None,
                "ram_peak_bytes": None,
                "disk_bytes": None,
                "active_seconds": active_seconds,
            },
            "exit_code": None,
            "stop_reason": stop_reason,
            "limits_before": None,
            "limits_after": None,
            "quota_before": quota_before,
            "quota_after": quota_after,
            "limit_reset_at": None,
            "retries": 0,
            "attempts": int(task.get("attempts", 1)),
            "unknown_metrics": ["tokens", "limits", "actual_reasoning", "exit_code"],
            "error": error,
        }
        if task["executor"] == antigravity.EXECUTOR:
            metrics["provider_quota"] = stored_metrics.get("provider_quota") or {"before": None, "after": None}
        row = self.repository.finish(
            task["id"],
            status=status,
            finished_at=finished_at,
            exit_code=None,
            stop_reason=stop_reason,
            result_available=False,
            result_summary=None,
            metrics=metrics,
            error=error,
        )
        self.publisher.emit_terminal(row)


async def run_supervisor(settings: Settings) -> int:
    return await AgentSupervisor(settings).run()
