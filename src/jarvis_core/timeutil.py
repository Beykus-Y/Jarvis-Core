"""Time and JSON helpers with one canonical representation."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def isoformat(value: datetime) -> str:
    """Return a stable UTC ISO-8601 timestamp with millisecond precision and ``Z``."""

    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    value = value.astimezone(timezone.utc)
    return value.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def iso_in(seconds: float, *, now: datetime | None = None) -> str:
    return isoformat((now or utcnow()) + timedelta(seconds=seconds))


def canonical_json(value: Any) -> str:
    """Canonical JSON used for subscription identity and persisted arguments."""

    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def compact_json(value: Any) -> bytes:
    """Exact UTF-8 bytes used for webhook signing and transmission."""

    return json.dumps(
        value,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
