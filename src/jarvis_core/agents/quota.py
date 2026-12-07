"""Normalize OpenCode usage-limit observations for events.

The OpenCode endpoint is workspace-scoped and currently exposes the OpenCode Go
allowance as ``go.rolling``, ``go.weekly`` and ``go.monthly``. Each meter has a
raw ``percent``, ``limited`` and ``resetsAt`` value. OpenCode Go meters report used percentage. Only the known Go envelopes are
interpreted; unverified historical shapes retain raw values with unknown semantics.
See https://opencode.ai/docs/console/go/#usage and the matching experimental
endpoint contract at https://github.com/anomalyco/opencode/issues/62321.

Snapshots are deliberately small and safe to publish: raw envelopes, workspace
IDs/URLs, credentials, budgets and CLI errors never leave the worker/control
metric store.
"""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any

from ..timeutil import isoformat, parse_iso

QUOTA_SCHEMA_VERSION = 1
QUOTA_SOURCE = "opencode_usage_limits"
QUOTA_SCOPE = "workspace"
WINDOW_ORDER = ("rolling_5h", "weekly", "monthly")
_WINDOW_SOURCES = {
    "rolling_5h": "rolling",
    "weekly": "weekly",
    "monthly": "monthly",
}
_SNAPSHOT_STATUSES = {
    "observed",
    "unknown",
    "timeout",
    "unavailable",
    "invalid_response",
    "not_measured",
    "interrupted",
    "not_applicable",
}
_WINDOW_STATUSES = {"observed", "unknown", "not_applicable"}
_PERCENT_SEMANTICS = {"unknown", "used", "remaining"}


def _is_go_task(provider: Any, subscription: Any) -> bool:
    """The usage endpoint exposes the Go meter, not the task's chosen plan."""

    return provider == "opencode-go" and subscription == "OpenCode Go"


def _utc_timestamp(value: Any) -> str | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = _raw_number(value)
        if number is None:
            return None
        seconds = float(number)
        # OpenCode currently returns epoch milliseconds; accept seconds too so
        # the normalizer remains useful if the endpoint unit changes.
        if abs(seconds) >= 100_000_000_000:
            seconds /= 1000.0
        try:
            return isoformat(datetime.fromtimestamp(seconds, tz=timezone.utc))
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            numeric = float(text)
        except ValueError:
            try:
                return isoformat(parse_iso(text))
            except (TypeError, ValueError):
                return None
        return _utc_timestamp(numeric)
    return None


def _raw_number(value: Any) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        if math.isfinite(value):
            return value
    except OverflowError:
        pass
    return None


def _raw_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    return None


def _percent_fields(percent: Any, semantics: str) -> dict[str, Any]:
    raw = _raw_number(percent)
    known = raw is not None and 0 <= raw <= 100 and semantics in {"used", "remaining"}
    return {
        "percent": raw,
        "percent_semantics": semantics if known else "unknown",
        "used_percent": (raw if semantics == "used" else 100 - raw) if known else None,
        "remaining_percent": (100 - raw if semantics == "used" else raw) if known else None,
    }


def _window(source: str, value: Any, *, go_contract: bool, measured_at: str | None) -> dict[str, Any]:
    if not isinstance(value, dict):
        return unknown_window(source=source)

    percent = _raw_number(value.get("percent"))
    limited = _raw_bool(value.get("limited"))
    meter_status = value.get("status")
    if limited is None and isinstance(meter_status, str):
        limited = {"ok": False, "rate-limited": True}.get(meter_status)
    resets_at = _utc_timestamp(value.get("resetsAt", value.get("resets_at")))
    observed = percent is not None or limited is not None or resets_at is not None
    semantics = "used" if go_contract else "unknown"
    return {
        "status": "observed" if observed else "unknown",
        **_percent_fields(percent, semantics),
        "limited": limited,
        "resets_at": resets_at,
        "measured_at": measured_at if observed else None,
        "source_window": source,
    }


def _go_container(raw: Any) -> tuple[dict[str, Any] | None, bool]:
    if not isinstance(raw, dict):
        return None, False
    go = raw.get("go")
    if isinstance(go, dict):
        return go, True
    usage = raw.get("usage")
    if isinstance(usage, dict) and any(source in usage for source in _WINDOW_SOURCES.values()):
        return usage, True
    if any(source in raw for source in _WINDOW_SOURCES.values()):
        return raw, False
    return None, False


def unknown_window(*, status: str = "unknown", source: str = "rolling") -> dict[str, Any]:
    return {
        "status": status if isinstance(status, str) and status in _WINDOW_STATUSES else "unknown",
        **_percent_fields(None, "unknown"),
        "limited": None,
        "resets_at": None,
        "measured_at": None,
        "source_window": source,
    }


def _base_attribution() -> dict[str, Any]:
    return {
        "scope": QUOTA_SCOPE,
        "shared": True,
        "personal": False,
        "status": "not_attributable",
        "reasons": ["workspace_shared_quota"],
    }


def snapshot_from_limits(
    raw: Any,
    *,
    provider: str | None,
    subscription: str | None,
    measured_at: str | None,
    status: str = "observed",
) -> dict[str, Any]:
    """Build one normalized, publishable snapshot from a raw usage response."""

    normalized_measured_at = _utc_timestamp(measured_at)
    normalized_status = status if isinstance(status, str) and status in _SNAPSHOT_STATUSES else "unknown"
    if provider == "antigravity":
        return {
            "schema_version": QUOTA_SCHEMA_VERSION,
            "measured_at": None,
            "status": "unknown",
            "source": "unknown",
            "provider": provider,
            "subscription": subscription,
            "scope": QUOTA_SCOPE,
            "windows": {name: unknown_window(source=_WINDOW_SOURCES[name]) for name in WINDOW_ORDER},
            "attribution": _base_attribution(),
        }
    if not _is_go_task(provider, subscription):
        return {
            "schema_version": QUOTA_SCHEMA_VERSION,
            "measured_at": normalized_measured_at,
            "status": "not_applicable",
            "source": QUOTA_SOURCE,
            "provider": provider if isinstance(provider, str) else None,
            "subscription": subscription if isinstance(subscription, str) else None,
            "scope": QUOTA_SCOPE,
            "windows": {
                name: unknown_window(status="not_applicable", source=_WINDOW_SOURCES[name]) for name in WINDOW_ORDER
            },
            "attribution": _base_attribution(),
        }
    container, go_contract = _go_container(raw)
    windows = {
        name: _window(
            _WINDOW_SOURCES[name],
            container.get(_WINDOW_SOURCES[name]) if container is not None else None,
            go_contract=go_contract,
            measured_at=normalized_measured_at,
        )
        for name in WINDOW_ORDER
    }
    if normalized_status == "observed" and not any(window["status"] == "observed" for window in windows.values()):
        # The request succeeded but exposed no usable meters. Keep this
        # explicit instead of inventing zero usage.
        normalized_status = "unknown"

    return {
        "schema_version": QUOTA_SCHEMA_VERSION,
        "measured_at": normalized_measured_at,
        "status": normalized_status,
        "source": QUOTA_SOURCE,
        "provider": provider or None,
        "subscription": subscription or None,
        "scope": QUOTA_SCOPE,
        "windows": windows,
        "attribution": _base_attribution(),
    }


def unknown_snapshot(
    *,
    provider: str | None,
    subscription: str | None,
    measured_at: str | None = None,
    status: str = "unknown",
) -> dict[str, Any]:
    return snapshot_from_limits(
        None,
        provider=provider,
        subscription=subscription,
        measured_at=measured_at,
        status=status,
    )


def _sanitized_window(value: Any, name: str, measured_at: str | None) -> dict[str, Any]:
    source = _WINDOW_SOURCES[name]
    if not isinstance(value, dict):
        return unknown_window(source=source)
    status = value.get("status")
    if not isinstance(status, str) or status not in _WINDOW_STATUSES:
        status = "unknown"
    semantics = value.get("percent_semantics")
    if not isinstance(semantics, str) or semantics not in _PERCENT_SEMANTICS:
        semantics = "unknown"
    return {
        "status": status,
        **_percent_fields(value.get("percent"), semantics),
        "limited": _raw_bool(value.get("limited")),
        "resets_at": _utc_timestamp(value.get("resets_at")),
        "measured_at": measured_at if status == "observed" else None,
        "source_window": source,
    }


def normalize_snapshot(
    value: Any,
    *,
    provider: str | None,
    subscription: str | None,
    default_status: str = "unknown",
) -> dict[str, Any]:
    """Re-validate a stored/worker snapshot before publishing it.

    Worker spool files are group-writable, so control must not trust arbitrary
    keys from them. Only the normalized contract is copied; provider and
    subscription always come from the control-owned task row.
    """

    fallback_status = (
        default_status if isinstance(default_status, str) and default_status in _SNAPSHOT_STATUSES else "unknown"
    )
    if not _is_go_task(provider, subscription):
        return unknown_snapshot(
            provider=provider if isinstance(provider, str) else None,
            subscription=subscription if isinstance(subscription, str) else None,
            status="not_applicable",
        )
    if not isinstance(value, dict):
        return unknown_snapshot(
            provider=provider,
            subscription=subscription,
            status=fallback_status,
        )
    status = value.get("status")
    if not isinstance(status, str) or status not in _SNAPSHOT_STATUSES:
        status = fallback_status
    windows_value = value.get("windows") if isinstance(value.get("windows"), dict) else {}
    measured_at = _utc_timestamp(value.get("measured_at"))
    windows = {name: _sanitized_window(windows_value.get(name), name, measured_at) for name in WINDOW_ORDER}
    return {
        "schema_version": QUOTA_SCHEMA_VERSION,
        "measured_at": measured_at,
        "status": status,
        "source": QUOTA_SOURCE,
        "provider": provider or None,
        "subscription": subscription or None,
        "scope": QUOTA_SCOPE,
        "windows": windows,
        "attribution": _base_attribution(),
    }


def window_reset_detected(before: dict[str, Any], after: dict[str, Any]) -> bool:
    for name in WINDOW_ORDER:
        old = before.get("windows", {}).get(name, {})
        new = after.get("windows", {}).get(name, {})
        if old.get("status") != "observed" or new.get("status") != "observed":
            continue
        if old.get("resets_at") and new.get("resets_at") and old["resets_at"] != new["resets_at"]:
            return True
        old_percent = old.get("used_percent")
        new_percent = new.get("used_percent")
        if old_percent is not None and new_percent is not None and new_percent < old_percent:
            return True
    return False


def pair_attribution(
    before: dict[str, Any],
    after: dict[str, Any] | None,
    *,
    local_overlap: bool | None,
) -> dict[str, Any]:
    """Describe why no before/after delta is attributed to one agent."""

    reasons = ["workspace_shared_quota", "shared_delta_not_personal"]
    if local_overlap is True:
        reasons.append("local_task_overlap")
    elif local_overlap is False:
        # Absence of a known overlap is not evidence of individual usage.
        reasons.append("local_overlap_not_ruled_out")
    else:
        reasons.append("local_overlap_unknown")
    if before.get("status") != "observed" or (after is not None and after.get("status") != "observed"):
        reasons.append("observation_incomplete")
    if after is not None and window_reset_detected(before, after):
        reasons.append("window_reset_or_unknown")
    return {
        "scope": QUOTA_SCOPE,
        "shared": True,
        "personal": False,
        "status": "not_attributable",
        "reasons": reasons,
    }
