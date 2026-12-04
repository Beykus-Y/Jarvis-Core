"""Short-lived admission leases and heartbeat state for the isolated worker."""

from __future__ import annotations

import time
from datetime import timedelta
from pathlib import Path
from typing import Any

from ..timeutil import isoformat, parse_iso, utcnow
from .util import secure_read_json
from .worker_protocol import atomic_write_json

DEFAULT_CAPACITY = 1
MAX_CAPACITY = 4
LEASE_SECONDS = 30
LEASE_REFRESH_SECONDS = 10
LEASE_FILENAME = "worker-capacity.json"
STATE_FILENAME = "worker-state.json"


def write_capacity_lease(root: Path, capacity: int, *, ttl_seconds: int = LEASE_SECONDS) -> None:
    capacity = max(DEFAULT_CAPACITY, min(MAX_CAPACITY, int(capacity)))
    expires_at = isoformat(utcnow() + timedelta(seconds=ttl_seconds))
    atomic_write_json(
        root / LEASE_FILENAME,
        {"capacity": capacity, "expires_at": expires_at},
        root=root,
        mode=0o640,
    )


def read_capacity_lease(root: Path, *, maximum: int, now: float | None = None) -> int:
    """Return a valid leased capacity, or the safe one-slot default."""

    value = secure_read_json(root, root / LEASE_FILENAME, allowed_uids=None, max_bytes=4096)
    if not value or not isinstance(value.get("capacity"), int):
        return DEFAULT_CAPACITY
    capacity = value["capacity"]
    if not DEFAULT_CAPACITY <= capacity <= min(MAX_CAPACITY, maximum):
        return DEFAULT_CAPACITY
    try:
        expires = parse_iso(str(value["expires_at"])).timestamp()
    except (KeyError, ValueError, TypeError):
        return DEFAULT_CAPACITY
    return capacity if expires > (time.time() if now is None else now) else DEFAULT_CAPACITY


def write_worker_state(root: Path, state: dict[str, Any]) -> None:
    atomic_write_json(root / STATE_FILENAME, state, root=root, mode=0o640)


def read_worker_state(root: Path) -> dict[str, Any] | None:
    value = secure_read_json(root, root / STATE_FILENAME, allowed_uids=None, max_bytes=16 * 1024)
    if not value or not isinstance(value.get("heartbeat_at"), str):
        return None
    try:
        parse_iso(value["heartbeat_at"])
    except ValueError:
        return None
    return value
