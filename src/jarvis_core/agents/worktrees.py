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
        pool_path: Path | None = None,
    ) -> tuple[Path, str, str]:
        project_path = project_path.resolve()
        env = child_environment()
        env["GIT_TERMINAL_PROMPT"] = "0"
        if pool_path is not None:
            env.update(GIT_NO_REPLACE_OBJECTS="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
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
        root = self.settings.resolved_worktrees_root.resolve()
        worktree_path = pool_path or root / task_id
        if pool_path is not None and (
            pool_path.parent != root / ".antigravity-slots" or pool_path.name not in {"slot-1", "slot-2", "slot-3"}
        ):
            raise WorktreeError("invalid Antigravity pool path")
        if os.path.lexists(worktree_path):
            if run_id is None or retry_worktree != str(worktree_path) or base_sha is None:
                raise WorktreeError(f"worktree path already exists for task {task_id}")
            self._verify_retry(project_path, worktree_path, branch_name, base_sha.lower(), run_id, env, task_id=task_id)
            return worktree_path, branch_name, base_sha.lower()
        if retry_worktree is not None:
            raise WorktreeError("prepared worktree is missing; refusing to recreate it on retry")
        if pool_path is None:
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
            *([] if pool_path is None else ["-c", f"core.hooksPath={os.devnull}", "-c", "core.fsmonitor=false"]),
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
                **({} if pool_path is None else {"umask": 0o007}),
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise WorktreeError("worktree creation failed or timed out") from exc
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip()[:500]
            raise WorktreeError(f"worktree creation failed: {detail}")
        if pool_path is not None:
            # Git gets a child-only umask. The setgid parent supplies group
            # inheritance without trying to set a privileged bit at runtime.
            info = worktree_path.lstat()
            if (
                not stat.S_ISDIR(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_gid != worktree_path.parent.stat().st_gid
                or stat.S_IMODE(info.st_mode) != 0o2770
            ):
                raise WorktreeError("Antigravity slot checkout did not inherit the worktree group and mode 2770")
        elif self.settings.worker_isolated:
            ensure_shared_dir(worktree_path, self.settings.executor_group)
            make_tree_group_writable(worktree_path, self.settings.executor_group)
        if run_id is not None:
            self._remember(project_path, worktree_path, branch_name, base_sha, run_id, task_id=task_id)
        return worktree_path, branch_name, base_sha

    @staticmethod
    def verify_pool_base(project: Path, base_sha: str | None) -> None:
        if not base_sha or len(base_sha) not in {40, 64} or any(ch not in "0123456789abcdef" for ch in base_sha):
            raise WorktreeError("Antigravity pool requires a full verified SHA")
        env = child_environment()
        env.update(
            GIT_TERMINAL_PROMPT="0", GIT_NO_REPLACE_OBJECTS="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1"
        )
        try:
            ancestry = subprocess.run(
                [
                    "git",
                    "-c",
                    f"safe.directory={project}",
                    "-C",
                    str(project),
                    "merge-base",
                    "--is-ancestor",
                    base_sha,
                    "refs/remotes/origin/DEV",
                ],
                cwd=project,
                env=env,
                capture_output=True,
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise WorktreeError("could not verify Antigravity task base against origin/DEV") from exc
        if ancestry.returncode != 0:
            raise WorktreeError("Antigravity pool requires a verified origin/DEV commit")

    @staticmethod
    def archive_pool_worktree(project: Path, slot: Path, destination: Path) -> None:
        env = child_environment()
        env.update(GIT_TERMINAL_PROMPT="0", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        try:
            result = subprocess.run(
                [
                    "git",
                    "-c",
                    f"safe.directory={project}",
                    "-c",
                    f"core.hooksPath={os.devnull}",
                    "-c",
                    "core.fsmonitor=false",
                    "-C",
                    str(project),
                    "worktree",
                    "move",
                    str(slot),
                    str(destination),
                ],
                cwd=project,
                env=env,
                capture_output=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise WorktreeError("Antigravity worktree archive interrupted") from exc
        if result.returncode != 0:
            raise WorktreeError("Antigravity worktree archive failed")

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

    def _remember(
        self, project_path: Path, path: Path, branch: str, base_sha: str, run_id: str, *, task_id: str
    ) -> None:
        root = self._record_root()
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        record = self._record(project_path, path, branch, base_sha, run_id)
        secure_atomic_write(root, root / f"{task_id}.json", json.dumps(record).encode(), mode=0o600)

    def _verify_retry(
        self,
        project_path: Path,
        path: Path,
        branch: str,
        base_sha: str,
        run_id: str,
        env: dict[str, str],
        *,
        task_id: str,
    ) -> None:
        root = self._record_root()
        record = secure_read_json(root, root / f"{task_id}.json", allowed_uids={os.getuid()}, max_bytes=8192)
        if record is None or record != self._record(project_path, path, branch, base_sha, run_id):
            raise WorktreeError("existing worktree is not owned by this run")
        stage = "registration"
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
            stage = "status"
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
        except subprocess.TimeoutExpired as exc:
            raise WorktreeError(f"could not validate the prepared worktree: git_{stage}_timeout") from exc
        except subprocess.CalledProcessError as exc:
            category = _safe_retry_git_failure(exc.stderr)
            raise WorktreeError(
                f"could not validate the prepared worktree: git_{stage}_{category} (exit {exc.returncode})"
            ) from exc
        except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
            raise WorktreeError(f"could not validate the prepared worktree: git_{stage}_unavailable") from exc
        if status.stdout:
            raise WorktreeError("prepared worktree has local modifications")


def _safe_retry_git_failure(stderr: str | bytes | None) -> str:
    """Return only fixed categories; this error is delivered through the task terminal event."""
    if isinstance(stderr, bytes):
        stderr = stderr[:4096].decode(errors="replace")
    diagnostic = (stderr or "")[:4096].lower()
    if "detected dubious ownership" in diagnostic:
        return "dubious_ownership"
    if "permission denied" in diagnostic or "operation not permitted" in diagnostic:
        return "permission_denied"
    if "index.lock" in diagnostic and ("file exists" in diagnostic or "another git process" in diagnostic):
        return "index_locked"
    return "failed"
