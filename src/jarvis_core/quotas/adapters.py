"""Provider adapter boundary for the quota manager."""

from __future__ import annotations

from typing import Protocol

from .contract import (
    RATE_LIMITED,
    UNAUTHORIZED,
    UNAVAILABLE,
    UNSUPPORTED,
    QuotaSnapshot,
)


class QuotaCollectorError(Exception):
    """A collector failed with a stable, non-sensitive category."""

    status = UNAVAILABLE
    reason = "collector_unavailable"

    def __init__(self, reason: str | None = None) -> None:
        self.reason = reason or self.reason
        super().__init__(self.reason)


class QuotaUnauthorized(QuotaCollectorError):
    status = UNAUTHORIZED
    reason = "collector_unauthorized"


class QuotaUnsupported(QuotaCollectorError):
    status = UNSUPPORTED
    reason = "collector_unsupported"


class QuotaUnavailable(QuotaCollectorError):
    status = UNAVAILABLE
    reason = "collector_unavailable"


class QuotaTimeout(QuotaUnavailable):
    reason = "collector_timeout"


class QuotaRateLimited(QuotaCollectorError):
    status = RATE_LIMITED
    reason = "collector_rate_limited"

    def __init__(self, retry_after_seconds: float | None = None) -> None:
        self.retry_after_seconds = retry_after_seconds if retry_after_seconds and retry_after_seconds > 0 else None
        super().__init__("collector_rate_limited")


class QuotaAdapter(Protocol):
    """Collect normalized snapshots for one provider.

    Adapters receive an opaque local scope or ``None`` for discovery. They must
    never return credentials, raw envelopes, account/workspace identifiers,
    email, or paths. Provider/subscription/bucket spaces are always separate.
    """

    name: str

    @property
    def enabled(self) -> bool: ...

    @property
    def scope_hint(self) -> str | None: ...

    async def collect(self, scope: str | None, timeout_seconds: float) -> list[QuotaSnapshot]: ...
