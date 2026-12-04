"""OpenCode usage-limit collector and normalizer.

The CLI call is fixed and read-only: ``opencode api --standalone GET
/api/experimental/usage/limits``. It never starts a model. Raw workspace,
budget, and credit payloads are not stored or returned; only opaque local scope
identifiers and normalized windows are persisted.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
from collections.abc import Awaitable, Callable
from hashlib import sha256
from typing import Any

from ..timeutil import isoformat, utcnow
from .adapters import QuotaTimeout, QuotaUnavailable, QuotaUnsupported
from .contract import (
    FRESH,
    QuotaSnapshot,
    is_valid_scope,
    utc_timestamp,
    window_from_fields,
    window_kind_for_minutes,
)

SOURCE = "opencode-cli-usage"
_WINDOW_KEYS = frozenset({"rolling", "hourly", "daily", "weekly", "monthly", "five_hour"})
_SPACE_KEYS = frozenset({"free", "go", "pro", "business", "enterprise", "plus", "team"})


def _opaque_scope(workspace: Any) -> str:
    raw = ""
    if isinstance(workspace, dict):
        raw = str(workspace.get("id") or workspace.get("name") or "")
    digest = sha256(("jarvis-quota-opencode:" + raw).encode("utf-8")).hexdigest()[:16]
    return f"opencode-{digest}"


def _percent(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number < 0 or number > 100:
        return None
    return round(number, 3)


def _minutes(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        minutes = int(value)
    except (TypeError, ValueError):
        return None
    return minutes if 0 < minutes <= 525_600 else None


def _window_kind(window_id: str, minutes: int | None) -> str:
    if window_id == "five_hour":
        return "five_hour"
    if window_id in {"rolling", "hourly", "daily", "weekly", "monthly"}:
        return window_id
    return window_kind_for_minutes(minutes)


def parse_opencode_usage(
    payload: dict[str, Any],
    *,
    scope: str | None = None,
    measured_at: str | None = None,
    snapshot_prefix: str | None = None,
) -> list[QuotaSnapshot]:
    """Normalize an OpenCode usage-limits response.

    A bare ``percent`` field has no confirmed meaning in the upstream schema, so
    it is stored as ``raw_percent`` with ``raw_percent_semantics=unknown`` and
    both used/remaining stay null. Explicit used/remaining fields are honored.
    """

    data = payload.get("data") if isinstance(payload, dict) and isinstance(payload.get("data"), dict) else payload
    if not isinstance(data, dict):
        raise QuotaUnavailable("opencode_invalid_payload")
    local_scope = scope or _opaque_scope(data.get("workspace"))
    if not is_valid_scope(local_scope):
        raise QuotaUnavailable("invalid_opencode_scope")
    measured = measured_at or isoformat(utcnow())

    spaces: list[tuple[str | None, dict[str, Any]]] = []
    top_windows: dict[str, Any] = {}
    for name, value in data.items():
        if not isinstance(value, dict):
            continue
        windows = {key: item for key, item in value.items() if key in _WINDOW_KEYS and isinstance(item, dict)}
        if name in _SPACE_KEYS and windows:
            spaces.append((name, windows))
        elif name in _WINDOW_KEYS:
            top_windows[name] = value
    if top_windows:
        spaces.append((None, top_windows))
    if not spaces:
        raise QuotaUnavailable("opencode_usage_windows_missing")

    snapshots: list[QuotaSnapshot] = []
    for subscription, windows_by_id in spaces:
        windows = []
        for window_id, raw in windows_by_id.items():
            minutes = _minutes(raw.get("windowDurationMins") or raw.get("windowMinutes") or raw.get("durationMins"))
            used = _percent(raw.get("usedPercent", raw.get("used_percent")))
            remaining = _percent(raw.get("remainingPercent", raw.get("remaining_percent")))
            raw_percent = _percent(raw.get("percent"))
            semantics = "used" if used is not None else "remaining" if remaining is not None else "unknown"
            limited = raw.get("limited")
            resets_at = utc_timestamp(
                raw.get("resetsAt", raw.get("resets_at")),
                unit="milliseconds",
            )
            windows.append(
                window_from_fields(
                    bucket_id=window_id,
                    window_id=window_id,
                    window_kind=_window_kind(window_id, minutes),
                    window_minutes=minutes,
                    used_percent=used,
                    remaining_percent=remaining,
                    raw_percent=raw_percent,
                    raw_percent_semantics=semantics,
                    remaining_absolute=raw.get("remainingAbsolute", raw.get("remaining_absolute")),
                    unit=raw.get("unit") if isinstance(raw.get("unit"), str) else None,
                    limited=limited,
                    resets_at=resets_at,
                )
            )
        if not windows:
            continue
        digest = sha256(f"{local_scope}|{subscription or ''}|{measured}|{snapshot_prefix or ''}".encode()).hexdigest()[
            :24
        ]
        snapshots.append(
            QuotaSnapshot(
                snapshot_id="qs_" + digest,
                provider="opencode",
                subscription=subscription,
                scope=local_scope,
                measured_at=measured,
                source=SOURCE,
                status=FRESH,
                windows=tuple(windows),
            )
        )
    if not snapshots:
        raise QuotaUnavailable("opencode_usage_empty")
    return snapshots


async def _run_usage_command(binary: str, timeout_seconds: float) -> dict[str, Any]:
    process: asyncio.subprocess.Process | None = None
    env = {
        "HOME": os.environ.get("HOME", "/"),
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "TERM": "dumb",
        "NO_COLOR": "1",
    }
    try:
        process = await asyncio.create_subprocess_exec(
            binary,
            "api",
            "--standalone",
            "GET",
            "/api/experimental/usage/limits",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=env,
        )
        try:
            stdout, _ = await asyncio.wait_for(process.communicate(), timeout=timeout_seconds)
        except asyncio.TimeoutError as exc:
            raise QuotaTimeout("opencode_timeout") from exc
        if process.returncode != 0:
            raise QuotaUnavailable("opencode_command_failed")
        if len(stdout) > 2 * 1024 * 1024:
            raise QuotaUnavailable("opencode_response_too_large")
        try:
            payload = json.loads(stdout)
        except ValueError as exc:
            raise QuotaUnavailable("opencode_invalid_json") from exc
        if not isinstance(payload, dict):
            raise QuotaUnavailable("opencode_invalid_payload")
        return payload
    except FileNotFoundError as exc:
        raise QuotaUnavailable("opencode_binary_unavailable") from exc
    except PermissionError as exc:
        raise QuotaUnavailable("opencode_binary_unavailable") from exc
    except OSError as exc:
        raise QuotaUnavailable("opencode_collector_unavailable") from exc
    finally:
        if process is not None and process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()


class OpenCodeQuotaAdapter:
    name = "opencode"

    def __init__(
        self,
        *,
        enabled: bool,
        binary: str = "opencode",
        probe: Callable[[float], Awaitable[dict[str, Any]]] | None = None,
    ) -> None:
        self._enabled = enabled
        self._binary = binary
        self._probe = probe

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def scope_hint(self) -> str | None:
        return None

    async def collect(self, scope: str | None, timeout_seconds: float) -> list[QuotaSnapshot]:
        if not self._enabled:
            raise QuotaUnsupported("opencode_collector_disabled")
        if self._probe is not None:
            payload = await asyncio.wait_for(self._probe(timeout_seconds), timeout=timeout_seconds)
        else:
            payload = await _run_usage_command(self._binary, timeout_seconds)
        return parse_opencode_usage(payload, scope=scope)
