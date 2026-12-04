"""Safe creation of isolated git worktrees for agent tasks."""

from __future__ import annotations

import subprocess
from pathlib import Path

from ..config import Settings
from ..errors import WorktreeError
from .util import (
    child_environment,
    ensure_shared_dir,
    make_tree_group_writable,
    safe_child_path,
    validate_branch,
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
        worktree_path = safe_child_path(self.settings.resolved_worktrees_root, task_id)
        if worktree_path.exists():
            raise WorktreeError(f"worktree path already exists for task {task_id}")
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
        return worktree_path, branch_name, base_sha
