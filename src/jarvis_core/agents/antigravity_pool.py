"""Opt-in stable Antigravity paths, with durable control-owned leases."""

from __future__ import annotations

import json
import os
import stat
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..config import Settings
from ..errors import WorktreeError
from .util import secure_atomic_write, secure_read_json, validate_task_id
from .worktrees import WorktreeManager


class AntigravityPool:
    def __init__(
        self,
        settings: Settings,
        manager: WorktreeManager,
        *,
        stopped: Callable[[dict[str, Any]], bool],
        set_archive: Callable[[dict[str, Any], str], None],
    ) -> None:
        self.settings = settings
        self.manager = manager
        self.stopped = stopped
        self.set_archive = set_archive
        self.lock = threading.Lock()
        self.slots_root = settings.resolved_worktrees_root / ".antigravity-slots"
        self.state_root = settings.data_dir / "antigravity-pool"

    def prepare(
        self,
        task: dict[str, Any],
        project: Path,
        *,
        retry_worktree: str | None,
    ) -> tuple[Path, str, str]:
        self.manager.verify_pool_base(project, task.get("base_sha"))
        with self.lock:
            self._ensure_roots()
            candidates: list[tuple[Path, Path, dict[str, Any] | None]] = []
            in_use = 0
            for number in range(1, self.settings.antigravity_pool_size + 1):
                name = f"slot-{number}"
                slot, lease = self.slots_root / name, self.state_root / f"{name}.json"
                state = secure_read_json(self.state_root, lease, allowed_uids={os.getuid()}, max_bytes=8192)
                if state is None:
                    if not os.path.lexists(slot) and not os.path.lexists(lease):
                        candidates.append((slot, lease, None))
                    else:
                        in_use += 1
                    continue
                if state.get("slot") != str(slot) or state.get("phase") != "owned":
                    in_use += 1
                    continue
                if (state.get("task_id"), state.get("run_id")) == (task["id"], task["run_id"]):
                    if retry_worktree != str(slot):
                        raise WorktreeError("pooled worktree exists without a safe same-run retry")
                    return self._prepare(task, project, slot, retry_worktree=retry_worktree)
                if self.stopped(state):
                    candidates.append((slot, lease, state))
                else:
                    in_use += 1
            if in_use or not candidates:
                raise WorktreeError("Antigravity pool has no safely reusable slot")
            # Leave completed evidence where it is until a path needs reuse.
            for slot, lease, previous in sorted(candidates, key=lambda row: row[2] is not None):
                if previous is not None:
                    try:
                        self._archive(slot, previous)
                    except (OSError, ValueError, WorktreeError):
                        # A partial move is quarantined: never clean or adopt it.
                        continue
                state = {
                    "phase": "preparing",
                    "slot": str(slot),
                    "project": str(project),
                    "task_id": task["id"],
                    "run_id": task["run_id"],
                }
                self._save(lease, state)
                result = self._prepare(task, project, slot, retry_worktree=None)
                self._save(lease, {**state, "phase": "owned", "identity": self.manager._identity(slot)})
                return result
            raise WorktreeError("Antigravity pool worktree could not be archived safely")

    def _ensure_roots(self) -> None:
        # RestrictSUIDSGID=yes prohibits setting this bit from the service.
        # The operator prepares this exact parent; do not chmod it at runtime.
        try:
            slot_info = self.slots_root.lstat()
        except FileNotFoundError as exc:
            raise WorktreeError(
                "Antigravity slot parent is missing; provision .antigravity-slots as mode 2750"
            ) from exc
        parent_info = self.slots_root.parent.stat()
        if (
            not stat.S_ISDIR(slot_info.st_mode)
            or self.slots_root.resolve() != self.slots_root
            or slot_info.st_uid != os.getuid()
            or slot_info.st_gid != parent_info.st_gid
            or stat.S_IMODE(slot_info.st_mode) != 0o2750
        ):
            raise WorktreeError(
                "Antigravity slot parent needs supervisor ownership, the worktree group and exact mode 2750"
            )

        self.state_root.mkdir(mode=0o700, exist_ok=True)
        info = self.state_root.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
            or self.state_root.resolve() != self.state_root
        ):
            raise WorktreeError("Antigravity pool state directory is not controlled by the supervisor")

    def _prepare(
        self,
        task: dict[str, Any],
        project: Path,
        slot: Path,
        *,
        retry_worktree: str | None,
    ) -> tuple[Path, str, str]:
        return self.manager.prepare(
            task_id=task["id"],
            project_path=project,
            branch=task.get("branch"),
            worktree_label=None,
            base_sha=task.get("base_sha"),
            run_id=task["run_id"],
            retry_worktree=retry_worktree,
            pool_path=slot,
        )

    def _archive(self, slot: Path, old: dict[str, Any]) -> None:
        task_id = validate_task_id(old["task_id"])
        destination = self.slots_root.parent / task_id
        if os.path.lexists(destination) or self.manager._identity(slot) != old.get("identity"):
            raise WorktreeError("refusing to archive ambiguous Antigravity worktree")
        self.manager.archive_pool_worktree(Path(old["project"]), slot, destination)
        self.set_archive(old, str(destination))

    def _save(self, path: Path, state: dict[str, Any]) -> None:
        secure_atomic_write(self.state_root, path, json.dumps(state).encode(), mode=0o600)
