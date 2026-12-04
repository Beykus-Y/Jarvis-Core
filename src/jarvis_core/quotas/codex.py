"""Codex app-server collector.

Only the official stdio app-server is used, with a mandatory ``initialize`` /
``initialized`` handshake followed by the single read-only
``account/rateLimits/read`` call. The collector never starts a turn, logs in,
changes account state, consumes reset credits, or opens a network listener.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from hashlib import sha256
from pathlib import Path
from typing import Any

from ..timeutil import isoformat, utcnow
from .adapters import (
    QuotaCollectorError,
    QuotaRateLimited,
    QuotaTimeout,
    QuotaUnauthorized,
    QuotaUnavailable,
    QuotaUnsupported,
)
from .contract import (
    FRESH,
    QuotaSnapshot,
    is_valid_bucket,
    is_valid_scope,
    utc_timestamp,
    window_from_fields,
    window_kind_for_minutes,
)

SOURCE = "codex-app-server"
_ALLOWED_METHODS = frozenset({"initialize", "initialized", "account/rateLimits/read"})
_MAX_LINE_BYTES = 2 * 1024 * 1024


def _opaque_bucket(value: Any) -> str:
    text = value if isinstance(value, str) else ""
    if is_valid_bucket(text):
        return text
    digest = sha256(text.encode("utf-8")).hexdigest()[:16] if text else "default"
    return f"bucket_{digest}"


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


def _window_minutes(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        minutes = int(value)
    except (TypeError, ValueError):
        return None
    return minutes if 0 < minutes <= 525_600 else None


def parse_codex_rate_limits(
    result: dict[str, Any],
    *,
    scope: str,
    measured_at: str | None = None,
    snapshot_prefix: str | None = None,
) -> list[QuotaSnapshot]:
    """Normalize the documented ``account/rateLimits/read`` result.

    ``rateLimitsByLimitId`` is authoritative when present. The compatibility
    ``rateLimits`` view is used only as a fallback and is never merged into the
    multi-bucket view. Separate buckets/windows remain separate snapshots.
    """

    if not is_valid_scope(scope):
        raise QuotaUnavailable("invalid_codex_scope")
    measured = measured_at or isoformat(utcnow())
    buckets: list[tuple[str, dict[str, Any]]] = []
    multi = result.get("rateLimitsByLimitId")
    if isinstance(multi, dict) and multi:
        for key, value in multi.items():
            if isinstance(value, dict):
                buckets.append((str(key), value))
    else:
        fallback = result.get("rateLimits")
        if isinstance(fallback, dict):
            buckets.append((str(fallback.get("limitId") or "default"), fallback))
    if not buckets:
        raise QuotaUnavailable("codex_rate_limits_missing")

    snapshots: list[QuotaSnapshot] = []
    for fallback_id, bucket in buckets:
        bucket_id = _opaque_bucket(bucket.get("limitId") or fallback_id)
        subscription = _safe_subscription(bucket.get("planType") or result.get("planType"))
        windows = []
        for window_id in ("primary", "secondary"):
            raw = bucket.get(window_id)
            if not isinstance(raw, dict):
                continue
            minutes = _window_minutes(raw.get("windowDurationMins"))
            used = _percent(raw.get("usedPercent"))
            resets_at = utc_timestamp(raw.get("resetsAt"), unit="seconds")
            reached = bucket.get("rateLimitReachedType")
            limited = bool(reached) or (used is not None and used >= 100)
            windows.append(
                window_from_fields(
                    bucket_id=bucket_id,
                    window_id=window_id,
                    window_kind=window_kind_for_minutes(minutes),
                    window_minutes=minutes,
                    used_percent=used,
                    raw_percent=used,
                    raw_percent_semantics="used" if used is not None else "unknown",
                    limited=limited,
                    resets_at=resets_at,
                )
            )
        if not windows:
            continue
        digest = sha256(f"{scope}|{bucket_id}|{measured}|{snapshot_prefix or ''}".encode()).hexdigest()[:24]
        snapshots.append(
            QuotaSnapshot(
                snapshot_id="qs_" + digest,
                provider="codex",
                subscription=subscription,
                scope=scope,
                measured_at=measured,
                source=SOURCE,
                status=FRESH,
                windows=tuple(windows),
            )
        )
    if not snapshots:
        raise QuotaUnavailable("codex_rate_limits_empty")
    return snapshots


def _safe_subscription(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip().lower()
    return text[:64] if text else None


class CodexQuotaAdapter:
    name = "codex"

    def __init__(
        self,
        *,
        enabled: bool,
        binary: str = "codex",
        home: Path | None = None,
        scope: str = "codex-local",
    ) -> None:
        self._enabled = enabled
        self._binary = binary
        self._home = Path(home) if home is not None else None
        self._scope = scope

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def scope_hint(self) -> str | None:
        return self._scope

    async def collect(self, scope: str | None, timeout_seconds: float) -> list[QuotaSnapshot]:
        if not self._enabled:
            raise QuotaUnsupported("codex_collector_disabled")
        if scope is not None and scope != self._scope:
            raise QuotaUnsupported("codex_scope_unknown")
        if self._home is None or not self._home.is_dir():
            raise QuotaUnavailable("codex_collector_home_unavailable")
        try:
            result = await asyncio.wait_for(
                _read_codex_rate_limits(self._binary, self._home, timeout_seconds),
                timeout=timeout_seconds,
            )
        except asyncio.TimeoutError as exc:
            raise QuotaTimeout("codex_timeout") from exc
        return parse_codex_rate_limits(result, scope=self._scope)


async def _read_codex_rate_limits(binary: str, home: Path, timeout_seconds: float) -> dict[str, Any]:
    env = {
        "HOME": str(home),
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "TERM": "dumb",
        "NO_COLOR": "1",
    }
    process: asyncio.subprocess.Process | None = None
    try:
        process = await asyncio.create_subprocess_exec(
            binary,
            "app-server",
            "--listen",
            "stdio://",
            cwd=str(home),
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=_MAX_LINE_BYTES,
        )
        assert process.stdin is not None
        assert process.stdout is not None
        _send(
            process,
            {
                "method": "initialize",
                "id": 0,
                "params": {
                    "clientInfo": {
                        "name": "jarvis_core_quota",
                        "title": "Jarvis Core Quota Collector",
                        "version": "0.2.0",
                    }
                },
            },
        )
        response = await _read_response(process, expected_id=0, timeout_seconds=timeout_seconds)
        if response.get("error") is not None:
            raise _map_rpc_error(response["error"])
        _send(process, {"method": "initialized", "params": {}})
        _send(process, {"method": "account/rateLimits/read", "id": 1})
        response = await _read_response(process, expected_id=1, timeout_seconds=timeout_seconds)
        if response.get("error") is not None:
            raise _map_rpc_error(response["error"])
        result = response.get("result")
        if not isinstance(result, dict):
            raise QuotaUnavailable("codex_invalid_response")
        return result
    except FileNotFoundError as exc:
        raise QuotaUnavailable("codex_binary_unavailable") from exc
    except PermissionError as exc:
        raise QuotaUnavailable("codex_binary_unavailable") from exc
    except OSError as exc:
        raise QuotaUnavailable("codex_collector_unavailable") from exc
    finally:
        if process is not None:
            await _stop_process(process)


def _send(process: asyncio.subprocess.Process, message: dict[str, Any]) -> None:
    method = message.get("method")
    if method not in _ALLOWED_METHODS:
        raise QuotaUnavailable("codex_method_not_allowed")
    assert process.stdin is not None
    process.stdin.write((json.dumps(message, separators=(",", ":")) + "\n").encode("utf-8"))
    assert process.stdin is not None


async def _read_response(
    process: asyncio.subprocess.Process,
    *,
    expected_id: int,
    timeout_seconds: float,
) -> dict[str, Any]:
    assert process.stdout is not None
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_seconds
    while True:
        remaining = deadline - loop.time()
        if remaining <= 0:
            raise QuotaTimeout("codex_timeout")
        try:
            line = await asyncio.wait_for(process.stdout.readline(), timeout=remaining)
        except asyncio.LimitOverrunError as exc:
            raise QuotaUnavailable("codex_response_too_large") from exc
        if not line:
            raise QuotaUnavailable("codex_process_closed")
        try:
            message = json.loads(line)
        except ValueError as exc:
            raise QuotaUnavailable("codex_invalid_json") from exc
        if not isinstance(message, dict):
            continue
        if message.get("id") == expected_id and "method" not in message:
            return message
        if "method" in message and "id" in message:
            # Reject unsupported server-initiated requests without exposing details.
            _send_error(process, message["id"], -32601, "Method not found")
        # Ignore unrelated notifications, including account/rateLimits/updated.


def _send_error(process: asyncio.subprocess.Process, request_id: Any, code: int, message: str) -> None:
    if process.stdin is None or process.stdin.is_closing():
        return
    payload = {"id": request_id, "error": {"code": code, "message": message}}
    process.stdin.write((json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8"))


def _map_rpc_error(error: Any) -> QuotaCollectorError:
    text = ""
    code: Any = None
    retry_after = None
    if isinstance(error, dict):
        code = error.get("code")
        raw = error.get("message")
        if isinstance(raw, str):
            text = raw.lower()
        data = error.get("data")
        if isinstance(data, dict):
            for key in ("retryAfterSeconds", "retry_after_seconds"):
                value = data.get(key)
                if isinstance(value, (int, float)) and value > 0:
                    retry_after = float(value)
                    break
            if retry_after is None:
                value = data.get("retryAfterMs")
                if isinstance(value, (int, float)) and value > 0:
                    retry_after = float(value) / 1000.0
    if code == -32001 or "overload" in text or "rate limit" in text:
        return QuotaRateLimited(retry_after)
    if "auth" in text or "login" in text or "unauthorized" in text or code in {-32000, 401}:
        return QuotaUnauthorized()
    return QuotaUnavailable("codex_rpc_error")


async def _stop_process(process: asyncio.subprocess.Process) -> None:
    if process.stdin is not None:
        with contextlib.suppress(Exception):
            process.stdin.close()
    if process.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            process.terminate()
        try:
            await asyncio.wait_for(process.wait(), timeout=3)
        except asyncio.TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            with contextlib.suppress(Exception):
                await process.wait()
    elif process.stdout is not None:
        with contextlib.suppress(Exception):
            process.stdout.feed_eof()
