"""Safe creation of isolated git worktrees for agent tasks."""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

from ..config import Settings
from ..errors import WorktreeError
from .util import (
    child_environment,
    ensure_shared_dir,
    make_tree_group_writable,
    secure_atomic_write,
    secure_read_json,
    secure_read_text,
    validate_branch,
    validate_task_id,
)


class WorktreeManager:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def prepare(
        self,
        *,
        task_id: str,
        project_path: Path,
        branch: str | None,
        worktree_label: str | None,
        base_sha: str | None,
        retry_worktree: str | None = None,
        run_id: str | None = None,
    ) -> tuple[Path, str, str]:
        project_path = project_path.resolve()
        env = child_environment()
        env["GIT_TERMINAL_PROMPT"] = "0"
        # Trust only the configured repository root and this task's worktree.
        env["GIT_CONFIG_COUNT"] = "1"
        env["GIT_CONFIG_KEY_0"] = "safe.directory"
        env["GIT_CONFIG_VALUE_0"] = str(project_path)
        try:
            top = subprocess.run(
                ["git", "-C", str(project_path), "rev-parse", "--show-toplevel"],
                cwd=project_path,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise WorktreeError("git is unavailable or timed out") from exc
        if top.returncode != 0:
            raise WorktreeError("project is not a git repository")
        if Path(top.stdout.strip()).resolve() != project_path:
            raise WorktreeError("project must be the git repository root")

        branch_name = validate_branch(branch) if branch else f"jarvis/{task_id}"
        # Do not resolve the task leaf: an existing symlink there is a conflict,
        # not authorization to adopt its target.
        task_id = validate_task_id(task_id)
        if task_id in {".", ".."}:
            raise WorktreeError("task ID cannot name a parent or current directory")
        worktree_path = self.settings.resolved_worktrees_root.resolve() / task_id
        if os.path.lexists(worktree_path):
            if run_id is None or retry_worktree != str(worktree_path) or base_sha is None:
                raise WorktreeError(f"worktree path already exists for task {task_id}")
            self._verify_retry(project_path, worktree_path, branch_name, base_sha.lower(), run_id, env)
            return worktree_path, branch_name, base_sha.lower()
        if retry_worktree is not None:
            raise WorktreeError("prepared worktree is missing; refusing to recreate it on retry")
        ensure_shared_dir(worktree_path.parent, self.settings.executor_group)
        branch_check = subprocess.run(
            [
                "git",
                "-c",
                f"safe.directory={project_path}",
                "-C",
                str(project_path),
                "show-ref",
                "--verify",
                "--quiet",
                f"refs/heads/{branch_name}",
            ],
            cwd=project_path,
            env=env,
            timeout=30,
            check=False,
        )
        if branch_check.returncode == 0:
            raise WorktreeError(f"task branch already exists: {branch_name}; choose a unique branch name")
        if not base_sha:
            # v4 queued tasks predate persisted base commits. Resolve local
            # HEAD once at dequeue time; never fetch or change the main copy.
            base_result = subprocess.run(
                [
                    "git",
                    "-c",
                    f"safe.directory={project_path}",
                    "-C",
                    str(project_path),
                    "rev-parse",
                    "--verify",
                    "HEAD^{commit}",
                ],
                cwd=project_path,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            if base_result.returncode != 0:
                raise WorktreeError("legacy task base is unavailable: local HEAD does not resolve to a commit")
            base_sha = base_result.stdout.strip().lower()
        if len(base_sha) not in {40, 64} or any(ch not in "0123456789abcdef" for ch in base_sha.lower()):
            raise WorktreeError("verified base commit SHA is missing or invalid")
        base_sha = base_sha.lower()
        try:
            verified = subprocess.run(
                ["git", "-C", str(project_path), "rev-parse", "--verify", f"{base_sha}^{{commit}}"],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
                check=True,
            ).stdout.strip()
        except (OSError, subprocess.SubprocessError) as exc:
            raise WorktreeError("verified base commit is not available in this repository") from exc
        if verified != base_sha:
            raise WorktreeError("verified base commit does not match the requested SHA")
        argv = [
            "git",
            "-c",
            f"safe.directory={project_path}",
            "-C",
            str(project_path),
            "worktree",
            "add",
            str(worktree_path),
            "-b",
            branch_name,
            base_sha,
        ]
        try:
            result = subprocess.run(
                argv,
                cwd=project_path,
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise WorktreeError("worktree creation failed or timed out") from exc
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip()[:500]
            raise WorktreeError(f"worktree creation failed: {detail}")
        if self.settings.worker_isolated:
            ensure_shared_dir(worktree_path, self.settings.executor_group)
            make_tree_group_writable(worktree_path, self.settings.executor_group)
        if run_id is not None:
            self._remember(project_path, worktree_path, branch_name, base_sha, run_id)
        return worktree_path, branch_name, base_sha

    def _record_root(self) -> Path:
        # Only the control services can access data_dir; the shared worker
        # cannot manufacture ownership or replace an existing record.
        return self.settings.data_dir / "agent-worktree-ownership"

    @staticmethod
    def _identity(path: Path) -> dict[str, object]:
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode):
            raise WorktreeError("prepared worktree is not a real directory")
        link = secure_read_text(path, path / ".git", allowed_uids={os.getuid()}, max_bytes=4096)
        if link is None or not link.startswith("gitdir: "):
            raise WorktreeError("prepared worktree lacks a trusted Git link")
        return {"device": info.st_dev, "inode": info.st_ino, "git_link": link}

    def _record(self, project_path: Path, path: Path, branch: str, base_sha: str, run_id: str) -> dict[str, object]:
        return {
            "run_id": run_id,
            "project": str(project_path),
            "path": str(path),
            "branch": branch,
            "base_sha": base_sha,
            **self._identity(path),
        }

    def _remember(self, project_path: Path, path: Path, branch: str, base_sha: str, run_id: str) -> None:
        root = self._record_root()
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        record = self._record(project_path, path, branch, base_sha, run_id)
        secure_atomic_write(root, root / f"{path.name}.json", json.dumps(record).encode(), mode=0o600)

    def _verify_retry(
        self, project_path: Path, path: Path, branch: str, base_sha: str, run_id: str, env: dict[str, str]
    ) -> None:
        root = self._record_root()
        record = secure_read_json(root, root / f"{path.name}.json", allowed_uids={os.getuid()}, max_bytes=8192)
        if record is None or record != self._record(project_path, path, branch, base_sha, run_id):
            raise WorktreeError("existing worktree is not owned by this run")
        try:
            registered = subprocess.run(
                ["git", "-C", str(project_path), "worktree", "list", "--porcelain", "-z"],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
                check=True,
            ).stdout
            expected = {f"worktree {path}", f"HEAD {base_sha}", f"branch refs/heads/{branch}"}
            if not any(set(entry.split("\0")) == expected for entry in registered.strip("\0").split("\0\0")):
                raise WorktreeError("prepared worktree registration, branch or base commit changed")
            status_env = {
                **env,
                "GIT_CONFIG_COUNT": "2",
                "GIT_CONFIG_KEY_1": "safe.directory",
                "GIT_CONFIG_VALUE_1": str(path),
                "GIT_OPTIONAL_LOCKS": "0",
            }
            status = subprocess.run(
                [
                    "git",
                    "-c",
                    "core.fsmonitor=false",
                    "-C",
                    str(path),
                    "status",
                    "--porcelain=v1",
                    "-z",
                    "--untracked-files=all",
                    "--ignored=matching",
                    "--ignore-submodules=none",
                ],
                env=status_env,
                capture_output=True,
                timeout=30,
                check=True,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise WorktreeError("could not validate the prepared worktree") from exc
        if status.stdout:
            raise WorktreeError("prepared worktree has local modifications")
