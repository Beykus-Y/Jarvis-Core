"""Path, environment, and small utility helpers for agent execution."""

from __future__ import annotations

import contextlib
import grp
import hashlib
import json
import os
import re
import stat
from pathlib import Path
from typing import Any

from ..config import Settings
from ..errors import AgentValidationError, ProjectNotAllowed

SAFE_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
SAFE_PROJECT = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
SAFE_BRANCH = re.compile(r"^[A-Za-z0-9._/-]{1,128}$")
SAFE_VARIANT = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
PROVIDER_SUBSCRIPTIONS = {
    "opencode": "OpenCode Personal",
    "opencode-go": "OpenCode Go",
    "alibaba-token-plan": "Alibaba Token Plan",
}
_BASE_ENV_KEYS = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "TERM", "SHELL")


def provider_for_model(model: str) -> str:
    return model.split("/", 1)[0]


def subscription_for_model(model: str) -> str | None:
    return PROVIDER_SUBSCRIPTIONS.get(provider_for_model(model))


def validate_task_id(value: str) -> str:
    if not SAFE_ID.fullmatch(value):
        raise AgentValidationError("task_id must match [A-Za-z0-9._-]{1,64}")
    return value


def validate_branch(value: str) -> str:
    if (
        not SAFE_BRANCH.fullmatch(value)
        or value.startswith(("-", "/", "."))
        or value.endswith(("/", "."))
        or ".." in value
        or "@{" in value
        or "//" in value
    ):
        raise AgentValidationError("branch is not a safe git ref")
    return value


def validate_variant(value: str) -> str:
    if not SAFE_VARIANT.fullmatch(value):
        raise AgentValidationError("reasoning variant must match [A-Za-z0-9._-]{1,64}")
    return value


def resolve_project(settings: Settings, project: str) -> Path:
    root = settings.resolved_projects_root
    if root is None:
        raise ProjectNotAllowed("JARVIS_PROJECTS_ROOT is not configured")
    if not SAFE_PROJECT.fullmatch(project) or project in {".", ".."}:
        raise ProjectNotAllowed("project name is not allowed")
    candidate = (root / project).resolve()
    try:
        candidate.relative_to(root.resolve())
    except ValueError as exc:
        raise ProjectNotAllowed("project escapes the configured projects root") from exc
    if not candidate.is_dir():
        raise ProjectNotAllowed(f"project not found: {project}")
    return candidate


def safe_child_path(root: Path, *parts: str) -> Path:
    candidate = root.joinpath(*parts).resolve()
    try:
        candidate.relative_to(root.resolve())
    except ValueError as exc:
        raise AgentValidationError("path escapes the configured root") from exc
    return candidate


def child_environment(*, home: str | None = None, tmpdir: str | None = None) -> dict[str, str]:
    """Build a minimal environment that never forwards Jarvis secrets or user tokens."""

    env = {key: os.environ[key] for key in _BASE_ENV_KEYS if key in os.environ}
    if home:
        env["HOME"] = home
    if tmpdir:
        env["TMPDIR"] = tmpdir
    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def request_fingerprint(payload: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def shared_group_gid(group: str) -> int | None:
    try:
        return grp.getgrnam(group).gr_gid
    except KeyError:
        return None


def ensure_shared_dir(path: Path, group: str, *, mode: int = 0o2770) -> None:
    path.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(path, mode)
    gid = shared_group_gid(group)
    if gid is not None:
        with contextlib.suppress(OSError):
            os.chown(path, -1, gid)


def make_tree_group_writable(path: Path, group: str) -> None:
    """Grant the executor group write access to a freshly created worktree.

    The supervisor creates the worktree as the control user, then the worker
    user needs to modify files. Group ownership is inherited from the shared
    setgid parent; this walk adds group write/execute bits.
    """

    gid = shared_group_gid(group)
    for directory, dirnames, filenames in os.walk(path):
        entries = [Path(directory), *[Path(directory) / name for name in dirnames + filenames]]
        for full in entries:
            try:
                info = os.lstat(full)
            except OSError:
                continue
            if stat.S_ISLNK(info.st_mode):
                continue
            if gid is not None:
                with contextlib.suppress(OSError):
                    os.chown(full, -1, gid)
            with contextlib.suppress(OSError):
                os.chmod(full, stat.S_IMODE(info.st_mode) | (0o770 if full.is_dir() else 0o660))


def strip_ansi(value: str) -> str:
    return ANSI.sub("", value)


def read_tail(path: Path, limit: int) -> str:
    if not path.exists() or not path.is_file():
        return ""
    size = path.stat().st_size
    with path.open("rb") as handle:
        handle.seek(max(0, size - limit))
        return strip_ansi(handle.read().decode("utf-8", errors="replace"))


def read_slice(path: Path, *, offset: int, limit: int) -> tuple[str, int, bool]:
    if not path.exists() or not path.is_file():
        return "", 0, False
    size = path.stat().st_size
    offset = max(0, min(offset, size))
    with path.open("rb") as handle:
        handle.seek(offset)
        data = handle.read(limit)
    next_offset = offset + len(data)
    return strip_ansi(data.decode("utf-8", errors="replace")), next_offset, next_offset < size


def disk_usage(root: Path, *, max_entries: int = 200_000) -> int | None:
    if not root.exists():
        return 0
    total = 0
    seen = 0
    try:
        for directory, _dirnames, filenames in os.walk(root, followlinks=False):
            for name in filenames:
                seen += 1
                if seen > max_entries:
                    return None
                try:
                    total += os.lstat(os.path.join(directory, name)).st_size
                except OSError:
                    continue
    except OSError:
        return None
    return total
