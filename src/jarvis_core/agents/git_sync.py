"""Bounded synchronization of one exact branch from the configured origin."""

from __future__ import annotations

import fcntl
import hashlib
import os
import re
import subprocess
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from ..errors import AgentValidationError

_SAFE_BRANCH = re.compile(r"^[A-Za-z0-9._/-]{1,128}$")
_FETCH_TIMEOUT_SECONDS = 30


def validate_remote_branch(branch: str) -> str:
    if (
        not _SAFE_BRANCH.fullmatch(branch)
        or branch.startswith(("-", "/", "."))
        or branch.endswith(("/", "."))
        or ".." in branch
        or "@{" in branch
        or "//" in branch
        or branch == "HEAD"
    ):
        raise AgentValidationError("branch is not a safe remote branch name")
    checked = subprocess.run(
        ["git", "check-ref-format", f"refs/heads/{branch}"],
        capture_output=True,
        timeout=5,
        check=False,
    )
    if checked.returncode:
        raise AgentValidationError("branch is not a safe remote branch name")
    return branch


@contextmanager
def project_sync_lock(lock_root: Path, project: str, *, timeout_seconds: float | None = None) -> Iterator[None]:
    """Serialize sync and task admission across processes without touching a worktree."""
    lock_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_name = hashlib.sha256(project.encode("utf-8")).hexdigest() + ".lock"
    fd = os.open(
        lock_root / lock_name,
        os.O_CREAT | os.O_RDWR | os.O_CLOEXEC | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    try:
        if timeout_seconds is None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        else:
            deadline = time.monotonic() + timeout_seconds
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise AgentValidationError("project sync is busy") from None
                    time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


class ProjectGitSync:
    """Fetch only origin/refs/heads/<branch> into its matching tracking ref."""

    def __init__(self, *, timeout_seconds: int = _FETCH_TIMEOUT_SECONDS) -> None:
        self.timeout_seconds = timeout_seconds

    def sync(self, project_path: Path, branch: str) -> dict[str, str | None]:
        branch = validate_remote_branch(branch)
        tracking_ref = f"refs/remotes/origin/{branch}"
        before = self._resolve(project_path, tracking_ref)
        try:
            remote = self._run(project_path, ["config", "--get", "remote.origin.url"], timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            return self._result(before, before, "failed", "repository_unavailable")
        if remote.returncode != 0 or not remote.stdout.strip():
            return self._result(before, before, "failed", "trusted_origin_unconfigured")

        env = os.environ.copy()
        env["GIT_TERMINAL_PROMPT"] = "0"
        env["GIT_OPTIONAL_LOCKS"] = "0"
        env.pop("GIT_ASKPASS", None)
        env.pop("SSH_ASKPASS", None)
        staged_ref = f"refs/jarvis-sync/{uuid.uuid4().hex}"
        result: dict[str, str | None] | None = None
        cleanup_ok = True
        try:
            try:
                fetched = self._run(
                    project_path,
                    [
                        "-c",
                        "core.sshCommand=ssh -oBatchMode=yes",
                        "fetch",
                        "--quiet",
                        "--no-tags",
                        "--no-recurse-submodules",
                        "--no-write-fetch-head",
                        "--refmap=",
                        "origin",
                        f"refs/heads/{branch}:{staged_ref}",
                    ],
                    timeout=self.timeout_seconds,
                    env=env,
                    quiet=True,
                )
            except subprocess.TimeoutExpired:
                after = self._resolve(project_path, tracking_ref)
                result = self._result(before, after, "failed", "fetch_timeout")
            except OSError:
                result = self._result(before, before, "failed", "fetch_unavailable")

            if result is None and fetched.returncode != 0:
                after = self._resolve(project_path, tracking_ref)
                result = self._result(before, after, "failed", "fetch_rejected")
            candidate = self._resolve(project_path, staged_ref) if result is None else None
            if result is None and candidate is None:
                result = self._result(before, before, "failed", "remote_branch_unavailable")
            if result is None and before is not None and candidate != before:
                try:
                    ancestor = self._run(project_path, ["merge-base", "--is-ancestor", before, candidate], timeout=5)
                except (OSError, subprocess.TimeoutExpired):
                    result = self._result(before, before, "failed", "ancestry_check_failed")
                else:
                    if ancestor.returncode != 0:
                        reason = "non_fast_forward" if ancestor.returncode == 1 else "ancestry_check_failed"
                        result = self._result(before, before, "failed", reason)
            if result is None:
                try:
                    zero_sha = "0" * self._object_id_length(project_path)
                except (OSError, RuntimeError, subprocess.TimeoutExpired):
                    result = self._result(before, before, "failed", "object_format_unavailable")
            if result is None:
                old_value = before or zero_sha
                try:
                    moved = self._run(project_path, ["update-ref", tracking_ref, candidate, old_value], timeout=5)
                except (OSError, subprocess.TimeoutExpired):
                    result = self._result(
                        before, self._resolve(project_path, tracking_ref), "failed", "tracking_ref_update_failed"
                    )
                else:
                    after = self._resolve(project_path, tracking_ref)
                    if moved.returncode != 0:
                        result = self._result(before, after, "failed", "tracking_ref_update_failed")
                    elif after != candidate:
                        result = self._result(before, after, "failed", "tracking_ref_changed")
                    else:
                        result = self._result(before, after, "synced", None)
        finally:
            cleanup_ok = self._delete_ref(project_path, staged_ref)

        assert result is not None
        if result["result"] == "synced" and not cleanup_ok:
            return self._result(before, result["after_sha"], "failed", "temporary_ref_cleanup_failed")
        return result

    def _object_id_length(self, project_path: Path) -> int:
        result = self._run(project_path, ["rev-parse", "--show-object-format"], timeout=5)
        if result.returncode != 0:
            raise RuntimeError("git object format could not be verified")
        if result.stdout.strip() == "sha256":
            return 64
        if result.stdout.strip() == "sha1":
            return 40
        raise RuntimeError("git object format is unsupported")

    def _delete_ref(self, project_path: Path, ref: str) -> bool:
        try:
            return self._run(project_path, ["update-ref", "-d", ref], timeout=5).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False

    @staticmethod
    def _result(before: str | None, after: str | None, result: str, reason: str | None) -> dict[str, str | None]:
        return {"before_sha": before, "after_sha": after, "result": result, "reason": reason}

    def _resolve(self, project_path: Path, ref: str) -> str | None:
        try:
            resolved = self._run(project_path, ["rev-parse", "--verify", f"{ref}^{{commit}}"], timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            return None
        if resolved.returncode != 0:
            return None
        value = resolved.stdout.strip().lower()
        return value if re.fullmatch(r"[0-9a-f]{40,64}", value) else None

    @staticmethod
    def _run(
        project_path: Path,
        args: list[str],
        *,
        timeout: int,
        env: dict[str, str] | None = None,
        quiet: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        output = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL} if quiet else {"capture_output": True}
        return subprocess.run(
            ["git", "-c", f"safe.directory={project_path}", "-C", str(project_path), *args],
            cwd=project_path,
            **output,
            text=True,
            timeout=timeout,
            check=False,
            env=env,
        )
