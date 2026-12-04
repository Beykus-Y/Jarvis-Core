"""Path, environment, and small utility helpers for agent execution."""

from __future__ import annotations

import contextlib
import errno
import grp
import hashlib
import json
import os
import pwd
import re
import secrets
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


def allowed_spool_uids(executor_user: str | None) -> set[int]:
    """UIDs allowed to own worker-produced spool files.

    The control user (current process) is always allowed so local tests and the
    direct mode keep working. In production the executor UID owns the files.
    """

    uids = {os.getuid()}
    if executor_user:
        with contextlib.suppress(KeyError):
            uids.add(pwd.getpwnam(executor_user).pw_uid)
    return uids


def worker_owned_uids(executor_user: str | None) -> set[int]:
    """Return only the UID that writes worker-owned status/heartbeat files."""

    if executor_user:
        try:
            return {pwd.getpwnam(executor_user).pw_uid}
        except KeyError:
            pass
    return {os.getuid()}


def _relative_parts(root: Path, path: Path) -> tuple[str, ...]:
    root_abs = os.path.abspath(os.fspath(root))
    path_abs = os.path.abspath(os.fspath(path))
    if os.path.commonpath([root_abs, path_abs]) != root_abs:
        raise PermissionError(errno.EACCES, "path escapes the root", str(path))
    relative = os.path.relpath(path_abs, root_abs)
    if relative == ".":
        return ()
    parts = tuple(part for part in relative.split(os.sep) if part and part != ".")
    if any(part == ".." for part in parts):
        raise PermissionError(errno.EACCES, "path escapes the root", str(path))
    return parts


def _open_dir_beneath(root: Path, path: Path) -> int:
    """Open a directory without following any symlink component."""

    parts = _relative_parts(root, path)
    fd = os.open(
        os.path.abspath(os.fspath(root)),
        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
    )
    try:
        for part in parts:
            next_fd = os.open(
                part,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                dir_fd=fd,
            )
            os.close(fd)
            fd = next_fd
        return fd
    except BaseException:
        os.close(fd)
        raise


def open_file_beneath(root: Path, path: Path) -> int:
    """Open a regular file below root using openat/O_NOFOLLOW, no symlink traversal."""

    parts = _relative_parts(root, path)
    if not parts:
        raise IsADirectoryError(errno.EISDIR, "path is the root", str(path))
    parent = root.joinpath(*parts[:-1]) if len(parts) > 1 else root
    fd = _open_dir_beneath(root, parent)
    try:
        return os.open(
            parts[-1],
            os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC,
            dir_fd=fd,
        )
    finally:
        os.close(fd)


def _stat_allowed(info: os.stat_result, allowed_uids: set[int] | None, max_bytes: int | None) -> None:
    if not stat.S_ISREG(info.st_mode):
        raise OSError(errno.EINVAL, "not a regular file")
    if info.st_mode & stat.S_IWOTH:
        raise PermissionError(errno.EACCES, "file is world-writable")
    if allowed_uids is not None and info.st_uid not in allowed_uids:
        raise PermissionError(errno.EACCES, "file is owned by an unexpected user")
    if max_bytes is not None and info.st_size > max_bytes:
        raise OSError(errno.EFBIG, "file is too large")


def secure_read_bytes(
    root: Path,
    path: Path,
    *,
    allowed_uids: set[int] | None,
    max_bytes: int | None = None,
) -> bytes | None:
    try:
        fd = open_file_beneath(root, path)
    except (OSError, PermissionError):
        return None
    try:
        info = os.fstat(fd)
        _stat_allowed(info, allowed_uids, max_bytes)
        chunks: list[bytes] = []
        remaining = info.st_size
        while True:
            chunk = os.read(fd, min(65536, remaining + 1) if remaining >= 0 else 65536)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
            if remaining <= 0:
                # Read a byte past the recorded size to detect concurrent growth.
                extra = os.read(fd, 1)
                if extra:
                    chunks.append(extra)
                break
        data = b"".join(chunks)
        if max_bytes is not None and len(data) > max_bytes:
            return None
        return data
    except (OSError, PermissionError):
        return None
    finally:
        os.close(fd)


def secure_is_regular(
    root: Path,
    path: Path,
    *,
    allowed_uids: set[int] | None,
) -> bool:
    try:
        fd = open_file_beneath(root, path)
    except OSError:
        return False
    try:
        _stat_allowed(os.fstat(fd), allowed_uids, None)
        return True
    except OSError:
        return False
    finally:
        os.close(fd)


def secure_read_text(
    root: Path,
    path: Path,
    *,
    allowed_uids: set[int] | None,
    max_bytes: int | None = None,
) -> str | None:
    data = secure_read_bytes(root, path, allowed_uids=allowed_uids, max_bytes=max_bytes)
    if data is None:
        return None
    return data.decode("utf-8", errors="replace")


def secure_read_json(
    root: Path,
    path: Path,
    *,
    allowed_uids: set[int] | None,
    max_bytes: int = 1024 * 1024,
) -> dict[str, Any] | None:
    text = secure_read_text(root, path, allowed_uids=allowed_uids, max_bytes=max_bytes)
    if text is None:
        return None
    try:
        payload = json.loads(text)
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def _open_checked(
    root: Path,
    path: Path,
    *,
    allowed_uids: set[int] | None,
    max_bytes: int | None,
) -> tuple[int, os.stat_result] | None:
    try:
        fd = open_file_beneath(root, path)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        _stat_allowed(info, allowed_uids, max_bytes)
        return fd, info
    except OSError:
        os.close(fd)
        return None


def secure_read_tail(
    root: Path,
    path: Path,
    limit: int,
    *,
    allowed_uids: set[int] | None,
) -> str:
    """Read only the tail of a log, without size-bounding the whole file."""

    opened = _open_checked(root, path, allowed_uids=allowed_uids, max_bytes=None)
    if opened is None:
        return ""
    fd, info = opened
    try:
        limit = max(1, limit)
        start = max(0, info.st_size - limit)
        os.lseek(fd, start, os.SEEK_SET)
        chunks: list[bytes] = []
        remaining = min(limit, info.st_size - start)
        while remaining > 0:
            chunk = os.read(fd, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return strip_ansi(b"".join(chunks).decode("utf-8", errors="replace"))
    except OSError:
        return ""
    finally:
        os.close(fd)


def secure_read_slice(
    root: Path,
    path: Path,
    *,
    offset: int,
    limit: int,
    allowed_uids: set[int] | None,
) -> tuple[str, int, bool]:
    opened = _open_checked(root, path, allowed_uids=allowed_uids, max_bytes=None)
    if opened is None:
        return "", 0, False
    fd, info = opened
    try:
        size = info.st_size
        offset = max(0, min(offset, size))
        limit = max(1, limit)
        os.lseek(fd, offset, os.SEEK_SET)
        chunks: list[bytes] = []
        remaining = min(limit, size - offset)
        while remaining > 0:
            chunk = os.read(fd, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        next_offset = offset + sum(len(chunk) for chunk in chunks)
        return (
            strip_ansi(b"".join(chunks).decode("utf-8", errors="replace")),
            next_offset,
            next_offset < size,
        )
    except OSError:
        return "", 0, False
    finally:
        os.close(fd)


def secure_list_files(
    root: Path,
    path: Path,
    *,
    allowed_uids: set[int] | None,
) -> list[dict[str, Any]]:
    try:
        fd = _open_dir_beneath(root, path)
    except OSError:
        return []
    entries: list[dict[str, Any]] = []
    try:
        with os.scandir(fd) as iterator:
            for entry in iterator:
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if not stat.S_ISREG(info.st_mode):
                    continue
                if allowed_uids is not None and info.st_uid not in allowed_uids:
                    continue
                entries.append({"name": entry.name, "bytes": info.st_size})
    except OSError:
        return []
    finally:
        os.close(fd)
    return sorted(entries, key=lambda item: item["name"])


def secure_atomic_write(
    root: Path,
    path: Path,
    data: bytes,
    *,
    mode: int = 0o640,
) -> None:
    """Atomically write below root without following symlinks or reusing temp names."""

    parts = _relative_parts(root, path)
    if not parts:
        raise IsADirectoryError(errno.EISDIR, "path is the root", str(path))
    parent = root.joinpath(*parts[:-1]) if len(parts) > 1 else root
    directory_fd = _open_dir_beneath(root, parent)
    name = parts[-1]
    temporary: str | None = None
    try:
        for _attempt in range(16):
            candidate = f".{name}.tmp-{secrets.token_hex(8)}"
            try:
                fd = os.open(
                    candidate,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                    mode,
                    dir_fd=directory_fd,
                )
            except FileExistsError:
                continue
            temporary = candidate
            break
        else:
            raise OSError(errno.EEXIST, "could not allocate a temporary file", str(path))
        try:
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                view = view[written:]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.rename(temporary, name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
        temporary = None
    finally:
        if temporary is not None:
            with contextlib.suppress(OSError):
                os.unlink(temporary, dir_fd=directory_fd)
        os.close(directory_fd)


def has_symlink_component(root: Path, path: Path) -> bool:
    """Return True if any existing component below root is a symlink."""

    try:
        parts = _relative_parts(root, path)
    except PermissionError:
        return True
    current = root
    for part in parts:
        current = current / part
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            return False
        except OSError:
            return True
        if stat.S_ISLNK(info.st_mode):
            return True
    return False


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
