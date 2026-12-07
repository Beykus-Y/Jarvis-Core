"""Owner-checked, expiring reservation records for the isolated worker spool.

This is a protocol layer only: the supervisor must obtain a matching worker
ack before claiming the exact queued task, and the worker must recheck cgroup
headroom immediately before spawn.
"""

from __future__ import annotations

import errno
import fcntl
import os
import re
import secrets
import stat
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from ..timeutil import isoformat, parse_iso, utcnow
from .util import secure_read_json
from .worker_protocol import atomic_write_json

SCHEMA_VERSION = 1
DEFAULT_TTL_SECONDS = 15
MAX_TTL_SECONDS = 30
DEFAULT_RESERVATION_BYTES = 768 * 1024 * 1024
DEFAULT_PRESSURE_MARGIN_BYTES = 128 * 1024 * 1024
_SAFE_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_SAFE_NONCE = re.compile(r"^[A-Za-z0-9_-]{32,128}$")
_REQUEST_FIELDS = {
    "schema_version",
    "task_id",
    "run_id",
    "nonce",
    "reservation_bytes",
    "created_at",
    "expires_at",
    "state",
}
_ACK_FIELDS = {
    "schema_version",
    "task_id",
    "run_id",
    "nonce",
    "reservation_bytes",
    "created_at",
    "expires_at",
    "request_state",
    "worker_epoch",
    "state",
    "reason",
    "observed_at",
    "memory_current_bytes",
    "memory_max_bytes",
    "total_reserved_bytes",
    "pressure_threshold_bytes",
}
_ACK_STATES = {"reserved", "rejected", "released"}
_REASONS = {"within_budget", "memory_pressure", "memory_unknown", "cancelled", "stale_request"}


@contextmanager
def reservation_guard(root: Path):
    """Serialize control/worker reservation transitions on a protected spool lock.

    The lock directory is not writable by the shared executor group, so a worker
    can acquire the lock but cannot replace its inode to bypass serialization.
    """
    root_info = root.lstat()
    if not stat.S_ISDIR(root_info.st_mode) or stat.S_ISLNK(root_info.st_mode):
        raise OSError(errno.EINVAL, "unsafe worker root")
    lock_dir = root / ".reservation-lock"
    with suppress(FileExistsError):
        # The worker spool is provisioned as a setgid directory, so the kernel
        # inherits its trusted group for this child. Do not request SGID or
        # change ownership here: installed worker units run with
        # RestrictSUIDSGID, where those operations can fail with EPERM.
        os.mkdir(lock_dir, 0o750)
    info = lock_dir.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or stat.S_ISLNK(info.st_mode)
        or info.st_gid != root_info.st_gid
        or stat.S_IMODE(info.st_mode) & 0o027
    ):
        raise PermissionError(errno.EACCES, "unsafe reservation lock directory")
    lock_path = lock_dir / "lock"
    try:
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o660)
        # The setgid lock directory gives the file its trusted group too.
        os.fchmod(fd, 0o660)
    except FileExistsError:
        fd = os.open(lock_path, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        lock_info = os.fstat(fd)
        if (
            not stat.S_ISREG(lock_info.st_mode)
            or lock_info.st_nlink != 1
            or lock_info.st_gid != root_info.st_gid
            or stat.S_IMODE(lock_info.st_mode) & 0o007
            or stat.S_IMODE(lock_info.st_mode) & 0o060 != 0o060
        ):
            raise PermissionError(errno.EACCES, "unsafe reservation lock file")
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


@dataclass(frozen=True)
class VerifiedReservation:
    task_id: str
    run_id: str
    nonce: str
    worker_epoch: str
    expires_at: str


def reservation_required(max_concurrency: int) -> bool:
    if type(max_concurrency) is not int or not 1 <= max_concurrency <= 3:
        raise ValueError("worker concurrency must be between 1 and 3")
    return max_concurrency > 1


def make_reservation_request(
    *,
    task_id: str,
    run_id: str,
    reservation_bytes: int,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    now: datetime | None = None,
    nonce: str | None = None,
) -> dict[str, Any]:
    timestamp = now or utcnow()
    if timestamp.tzinfo is None or timestamp.utcoffset() is None or not _valid_ttl(ttl_seconds):
        raise ValueError("reservation clock must be timezone-aware")
    token = nonce or secrets.token_urlsafe(32)
    request = {
        "schema_version": SCHEMA_VERSION,
        "task_id": task_id,
        "run_id": run_id,
        "nonce": token,
        "reservation_bytes": reservation_bytes,
        "created_at": isoformat(timestamp),
        "expires_at": isoformat(timestamp + timedelta(seconds=ttl_seconds)),
        "state": "reserve",
    }
    if not _valid_request(request):
        raise ValueError("reservation request fields are invalid")
    return request


def renew_reservation_request(
    request: dict[str, Any], *, ttl_seconds: int = DEFAULT_TTL_SECONDS, now: datetime | None = None
) -> dict[str, Any]:
    if not _valid_request(request) or request["state"] != "reserve" or not _valid_ttl(ttl_seconds):
        raise ValueError("cannot renew an invalid reservation")
    timestamp = now or utcnow()
    if timestamp.tzinfo is None or timestamp.utcoffset() is None:
        raise ValueError("reservation clock must be timezone-aware")
    if _expired(request["expires_at"], now=timestamp):
        raise ValueError("cannot renew an expired reservation")
    updated = dict(request)
    updated["created_at"] = isoformat(timestamp)
    updated["expires_at"] = isoformat(timestamp + timedelta(seconds=ttl_seconds))
    return updated


def write_reservation_request(root: Path, request: dict[str, Any], *, state: str | None = None) -> None:
    if not _valid_request(request):
        raise ValueError("reservation request fields are invalid")
    payload = dict(request)
    if state is not None:
        if state not in {"reserve", "release"}:
            raise ValueError("invalid reservation request state")
        payload["state"] = state
    with reservation_guard(root):
        atomic_write_json(_request_path(root, payload["task_id"]), payload, root=root, mode=0o660)


def read_reservation_request(
    root: Path,
    task_id: str,
    *,
    allowed_uids: set[int],
    now: datetime | None = None,
) -> dict[str, Any] | None:
    if not _valid_id(task_id):
        return None
    value = secure_read_json(root, _request_path(root, task_id), allowed_uids=allowed_uids, max_bytes=4096)
    if value is None or not _valid_request(value) or value["task_id"] != task_id:
        return None
    if _expired(value["expires_at"], now=now):
        return None
    return value


def write_reservation_ack(
    root: Path,
    request: dict[str, Any],
    *,
    state: str,
    reason: str,
    worker_epoch: str,
    control_uid: int | None = None,
    memory_current_bytes: int | None,
    memory_max_bytes: int | None,
    total_reserved_bytes: int | None = None,
    pressure_threshold_bytes: int | None = None,
) -> bool:
    if (
        not _valid_request(request)
        or state not in _ACK_STATES
        or reason not in _REASONS
        or not _valid_nonce(worker_epoch)
    ):
        raise ValueError("reservation acknowledgement fields are invalid")
    if (state in {"reserved", "rejected"} and request["state"] != "reserve") or (
        state == "released" and request["state"] != "release"
    ):
        raise ValueError("reservation acknowledgement does not match request state")
    if state == "reserved":
        if reason != "within_budget" or not _valid_integer(memory_current_bytes, minimum=0):
            raise ValueError("accepted reservation requires measured memory evidence")
        if (
            not _valid_integer(memory_max_bytes, minimum=1)
            or not _valid_integer(total_reserved_bytes, minimum=0)
            or not _valid_integer(pressure_threshold_bytes, minimum=1)
            or pressure_threshold_bytes > memory_max_bytes
            or memory_current_bytes > memory_max_bytes
            or memory_current_bytes + total_reserved_bytes + request["reservation_bytes"] > pressure_threshold_bytes
        ):
            raise ValueError("accepted reservation memory evidence is invalid")
    elif memory_current_bytes is not None and not _valid_integer(memory_current_bytes, minimum=0):
        raise ValueError("reservation memory observation is invalid")
    elif memory_max_bytes is not None and not _valid_integer(memory_max_bytes, minimum=1):
        raise ValueError("reservation memory limit is invalid")
    payload = {
        **request,
        "request_state": request["state"],
        "worker_epoch": worker_epoch,
        "state": state,
        "reason": reason,
        "observed_at": isoformat(utcnow()),
        "memory_current_bytes": memory_current_bytes,
        "memory_max_bytes": memory_max_bytes,
        "total_reserved_bytes": total_reserved_bytes,
        "pressure_threshold_bytes": pressure_threshold_bytes,
    }
    with reservation_guard(root):
        current = secure_read_json(
            root,
            _request_path(root, request["task_id"]),
            allowed_uids={root.stat().st_uid if control_uid is None else control_uid},
            max_bytes=4096,
        )
        if current != request:
            return False
        atomic_write_json(_ack_path(root, request["task_id"]), payload, root=root, mode=0o660)
    return True


def read_reservation_ack(
    root: Path,
    request: dict[str, Any],
    *,
    allowed_uids: set[int],
    now: datetime | None = None,
) -> dict[str, Any] | None:
    if not _valid_request(request):
        return None
    value = secure_read_json(root, _ack_path(root, request["task_id"]), allowed_uids=allowed_uids, max_bytes=4096)
    if value is None or set(value) != _ACK_FIELDS or not _valid_ack(value):
        return None
    for field in ("task_id", "run_id", "nonce", "reservation_bytes", "created_at", "expires_at"):
        if value[field] != request[field]:
            return None
    if value["request_state"] != request["state"]:
        return None
    if _expired(value["expires_at"], now=now):
        return None
    return value


def verify_reservation(
    request: dict[str, Any],
    ack: dict[str, Any] | None,
    *,
    expected_worker_epoch: str,
    now: datetime | None = None,
) -> VerifiedReservation | None:
    if not _valid_request(request) or request["state"] != "reserve" or ack is None or not _valid_ack(ack):
        return None
    matches = (
        ack["state"] == "reserved"
        and ack["reason"] == "within_budget"
        and all(
            ack[field] == request[field]
            for field in ("task_id", "run_id", "nonce", "reservation_bytes", "created_at", "expires_at")
        )
        and ack["request_state"] == request["state"]
        and ack["worker_epoch"] == expected_worker_epoch
    )
    if not matches or _expired(request["expires_at"], now=now):
        return None
    return VerifiedReservation(
        task_id=request["task_id"],
        run_id=request["run_id"],
        nonce=request["nonce"],
        worker_epoch=ack["worker_epoch"],
        expires_at=request["expires_at"],
    )


def reservation_is_confirmed(
    request: dict[str, Any], ack: dict[str, Any] | None, *, expected_worker_epoch: str | None = None
) -> bool:
    if expected_worker_epoch is None:
        return False
    return verify_reservation(request, ack, expected_worker_epoch=expected_worker_epoch) is not None


def _request_path(root: Path, task_id: str) -> Path:
    return root / "tasks" / task_id / "reservation-request.json"


def _ack_path(root: Path, task_id: str) -> Path:
    return root / "tasks" / task_id / "reservation-ack.json"


def _valid_request(value: dict[str, Any]) -> bool:
    if set(value) != _REQUEST_FIELDS or value.get("schema_version") != SCHEMA_VERSION:
        return False
    if (
        not _valid_id(value.get("task_id"))
        or not _valid_id(value.get("run_id"))
        or not isinstance(value.get("nonce"), str)
        or _SAFE_NONCE.fullmatch(value["nonce"]) is None
        or not _valid_integer(value.get("reservation_bytes"), minimum=1)
        or value.get("state") not in {"reserve", "release"}
        or not _valid_ttl_stamp(value.get("created_at"))
        or not _valid_ttl_stamp(value.get("expires_at"))
    ):
        return False
    created = parse_iso(value["created_at"])
    expires = parse_iso(value["expires_at"])
    return expires > created and (expires - created).total_seconds() <= MAX_TTL_SECONDS


def _valid_ack(value: dict[str, Any]) -> bool:
    request = {key: value.get(key) for key in _REQUEST_FIELDS}
    request["state"] = value.get("request_state")
    if set(value) != _ACK_FIELDS or not _valid_request(request):
        return False
    if value.get("state") not in _ACK_STATES or value.get("reason") not in _REASONS:
        return False
    if not _valid_nonce(value.get("worker_epoch")):
        return False
    if (value["state"] in {"reserved", "rejected"} and value["request_state"] != "reserve") or (
        value["state"] == "released" and value["request_state"] != "release"
    ):
        return False
    if not _valid_ttl_stamp(value.get("observed_at")):
        return False
    created_at = parse_iso(value["created_at"])
    expires_at = parse_iso(value["expires_at"])
    observed_at = parse_iso(value["observed_at"])
    if observed_at < created_at or observed_at > expires_at or observed_at > utcnow() + timedelta(seconds=5):
        return False
    current = value.get("memory_current_bytes")
    maximum = value.get("memory_max_bytes")
    if current is not None and not _valid_integer(current, minimum=0):
        return False
    if maximum is not None and not _valid_integer(maximum, minimum=1):
        return False
    total_reserved = value.get("total_reserved_bytes")
    if total_reserved is not None and not _valid_integer(total_reserved, minimum=0):
        return False
    threshold = value.get("pressure_threshold_bytes")
    if threshold is not None and not _valid_integer(threshold, minimum=1):
        return False
    if value["state"] == "reserved":
        return (
            value["reason"] == "within_budget"
            and _valid_integer(current, minimum=0)
            and _valid_integer(maximum, minimum=1)
            and current <= maximum
            and _valid_integer(total_reserved, minimum=0)
            and _valid_integer(threshold, minimum=1)
            and threshold <= maximum
            and current + total_reserved + value["reservation_bytes"] <= threshold
        )
    return True


def _expired(value: str, *, now: datetime | None) -> bool:
    current = now or utcnow()
    if current.tzinfo is None or current.utcoffset() is None:
        return True
    return parse_iso(value) <= current


def _valid_ttl_stamp(value: Any) -> bool:
    if not isinstance(value, str) or len(value) > 64:
        return False
    try:
        parsed = parse_iso(value)
        return parsed.tzinfo is not None and parsed.utcoffset() is not None
    except (ValueError, OverflowError):
        return False


def _valid_ttl(value: int) -> bool:
    return type(value) is int and 1 <= value <= MAX_TTL_SECONDS


def _valid_id(value: Any) -> bool:
    return isinstance(value, str) and _SAFE_ID.fullmatch(value) is not None


def _valid_nonce(value: Any) -> bool:
    return isinstance(value, str) and _SAFE_NONCE.fullmatch(value) is not None


def _valid_integer(value: Any, *, minimum: int) -> bool:
    return type(value) is int and value >= minimum
