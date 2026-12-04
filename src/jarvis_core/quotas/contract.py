"""Provider-neutral quota contract.

The contract is intentionally smaller than the raw provider payloads. It keeps
only normalized windows and opaque local scope identifiers. Raw envelopes,
account/workspace identifiers, credentials, prompts, paths, and credits never
enter a snapshot.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

FRESH = "fresh"
STALE = "stale"
UNAVAILABLE = "unavailable"
UNAUTHORIZED = "unauthorized"
RATE_LIMITED = "rate_limited"
UNSUPPORTED = "unsupported"

SNAPSHOT_STATUSES = frozenset({FRESH, STALE, UNAVAILABLE, UNAUTHORIZED, RATE_LIMITED, UNSUPPORTED})
WINDOW_KINDS = frozenset({"rolling", "five_hour", "daily", "weekly", "monthly", "custom", "unknown"})
PERCENT_SEMANTICS = frozenset({"used", "remaining", "unknown"})
PHASES = frozenset({"before", "after"})

_SCOPE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_CORRELATION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_BUCKET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")


def is_valid_scope(value: str) -> bool:
    """Return whether a local scope identifier is opaque and bounded."""

    return bool(_SCOPE_RE.fullmatch(value))


def is_valid_correlation(value: str) -> bool:
    return bool(_CORRELATION_RE.fullmatch(value))


def is_valid_bucket(value: str) -> bool:
    return bool(_BUCKET_RE.fullmatch(value))


def window_kind_for_minutes(minutes: int | None) -> str:
    """Classify a window from its provider-reported duration.

    No fixed set of windows is assumed: providers may add or remove windows.
    Unknown durations stay ``custom`` or ``unknown`` rather than being mapped to
    a guessed five-hour/weekly/monthly quota.
    """

    if minutes is None:
        return "unknown"
    if minutes == 300:
        return "five_hour"
    if minutes == 1_440:
        return "daily"
    if minutes == 10_080:
        return "weekly"
    if minutes == 43_200:
        return "monthly"
    if 0 < minutes <= 60:
        return "rolling"
    return "custom"


def utc_timestamp(value: float | int | None, *, unit: str) -> str | None:
    """Convert a Unix seconds/milliseconds value to a UTC ISO timestamp."""

    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if unit == "milliseconds":
        number /= 1000.0
    if number <= 0 or number > 253_402_300_799:  # year 9999; reject sentinel values
        return None
    try:
        return datetime.fromtimestamp(number, tz=timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    except (OverflowError, OSError, ValueError):
        return None


def _bounded_percent(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number < 0 or number > 100:
        return None
    return round(number, 3)


def _bounded_absolute(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number < 0:
        return None
    return number


@dataclass(frozen=True)
class QuotaKey:
    """Stable local key for one provider/scope/bucket window."""

    provider: str
    subscription: str | None
    scope: str
    bucket_id: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "subscription": self.subscription,
            "scope": self.scope,
            "bucket": self.bucket_id,
        }


@dataclass(frozen=True)
class QuotaWindow:
    """One normalized quota window.

    ``used_percent`` and ``remaining_percent`` are only populated when the
    adapter can prove the meaning of the source field. A raw percentage with
    unconfirmed semantics is retained as ``raw_percent`` with semantics
    ``unknown``; it is never silently treated as used or remaining.
    """

    bucket_id: str
    window_id: str
    window_kind: str
    window_minutes: int | None = None
    used_percent: float | None = None
    remaining_percent: float | None = None
    raw_percent: float | None = None
    raw_percent_semantics: str = "unknown"
    remaining_absolute: float | None = None
    unit: str | None = None
    limited: bool | None = None
    resets_at: str | None = None
    status: str = FRESH

    def __post_init__(self) -> None:
        if not is_valid_bucket(self.bucket_id):
            raise ValueError("invalid quota bucket id")
        if not is_valid_bucket(self.window_id):
            raise ValueError("invalid quota window id")
        if self.window_kind not in WINDOW_KINDS:
            raise ValueError("invalid quota window kind")
        if self.raw_percent_semantics not in PERCENT_SEMANTICS:
            raise ValueError("invalid raw percent semantics")
        if self.status not in SNAPSHOT_STATUSES:
            raise ValueError("invalid quota window status")

    def as_dict(self) -> dict[str, Any]:
        return {
            "bucket": self.bucket_id,
            "window": self.window_id,
            "window_kind": self.window_kind,
            "window_minutes": self.window_minutes,
            "used_percent": self.used_percent,
            "remaining_percent": self.remaining_percent,
            "raw_percent": self.raw_percent,
            "raw_percent_semantics": self.raw_percent_semantics,
            "remaining_absolute": self.remaining_absolute,
            "unit": self.unit,
            "limited": self.limited,
            "resets_at": self.resets_at,
            "status": self.status,
        }


@dataclass(frozen=True)
class QuotaSnapshot:
    """One measurement of one provider scope, grouped by bucket/window."""

    snapshot_id: str
    provider: str
    subscription: str | None
    scope: str
    measured_at: str
    source: str
    status: str
    windows: tuple[QuotaWindow, ...] = field(default_factory=tuple)
    correlation_id: str | None = None
    phase: str | None = None
    reason: str | None = None

    def __post_init__(self) -> None:
        if not is_valid_bucket(self.provider):
            raise ValueError("invalid quota provider")
        if self.status not in SNAPSHOT_STATUSES:
            raise ValueError("invalid quota snapshot status")
        if self.phase is not None and self.phase not in PHASES:
            raise ValueError("invalid quota snapshot phase")
        if self.correlation_id is not None and not is_valid_correlation(self.correlation_id):
            raise ValueError("invalid quota correlation id")
        if not is_valid_scope(self.scope):
            raise ValueError("invalid quota scope")

    def key(self, window: QuotaWindow) -> QuotaKey:
        return QuotaKey(self.provider, self.subscription, self.scope, window.bucket_id)

    def as_dict(self) -> dict[str, Any]:
        return {
            "snapshot_id": self.snapshot_id,
            "provider": self.provider,
            "subscription": self.subscription,
            "scope": self.scope,
            "measured_at": self.measured_at,
            "source": self.source,
            "status": self.status,
            "reason": self.reason,
            "correlation_id": self.correlation_id,
            "phase": self.phase,
            "windows": [window.as_dict() for window in self.windows],
        }


def window_from_fields(
    *,
    bucket_id: str,
    window_id: str,
    window_kind: str,
    window_minutes: int | None = None,
    used_percent: Any = None,
    remaining_percent: Any = None,
    raw_percent: Any = None,
    raw_percent_semantics: str = "unknown",
    remaining_absolute: Any = None,
    unit: str | None = None,
    limited: Any = None,
    resets_at: str | None = None,
    status: str = FRESH,
) -> QuotaWindow:
    """Build a window and normalize every numeric field to unknown/null-safe."""

    used = _bounded_percent(used_percent)
    remaining = _bounded_percent(remaining_percent)
    if used is not None and remaining is None:
        remaining = round(max(0.0, 100.0 - used), 3)
    if remaining is not None and used is None and raw_percent_semantics == "remaining":
        used = round(max(0.0, 100.0 - remaining), 3)
    limited_value = None
    if isinstance(limited, bool):
        limited_value = limited
    elif used is not None and used >= 100:
        limited_value = True
    return QuotaWindow(
        bucket_id=bucket_id,
        window_id=window_id,
        window_kind=window_kind if window_kind in WINDOW_KINDS else "unknown",
        window_minutes=window_minutes if isinstance(window_minutes, int) and window_minutes > 0 else None,
        used_percent=used,
        remaining_percent=remaining,
        raw_percent=_bounded_percent(raw_percent),
        raw_percent_semantics=raw_percent_semantics,
        remaining_absolute=_bounded_absolute(remaining_absolute),
        unit=unit,
        limited=limited_value,
        resets_at=resets_at,
        status=status,
    )
