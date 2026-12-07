"""Parse the observed Antigravity /usage quota block without retaining raw output."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Literal, TypedDict

QuotaGroup = Literal["gemini", "claude_and_gpt"]
QuotaWindow = Literal["weekly", "rolling_5h"]
QuotaUnknownReason = Literal[
    "capture_failed",
    "command_failed",
    "empty_output",
    "invalid_observation_time",
    "nonzero_exit",
    "output_limit_exceeded",
    "profile_unverified",
    "spawn_failed",
    "slash_commands_disabled",
    "timeout",
    "unrecognized_output",
]


class AntigravityQuotaWindow(TypedDict):
    remaining_percent: int
    resets_at: str | None


class AntigravityQuotaSnapshot(TypedDict):
    status: Literal["observed", "unknown"]
    source: Literal["antigravity_cli_usage"]
    scope: Literal["account_model_group"]
    measured_at: str | None
    groups: dict[QuotaGroup, dict[QuotaWindow, AntigravityQuotaWindow]]
    reason: QuotaUnknownReason | None


_GROUPS: dict[str, QuotaGroup] = {"Gemini Models": "gemini", "Claude and GPT models": "claude_and_gpt"}
_WINDOWS: dict[str, QuotaWindow] = {"Weekly Limit Remaining": "weekly", "Five Hour Limit Remaining": "rolling_5h"}
_ROW = re.compile(
    r"(Gemini Models|Claude and GPT models)[ \t]+"
    r"(Weekly Limit Remaining|Five Hour Limit Remaining)[ \t]+"
    r"(0|[1-9][0-9]{0,2})%[ \t]+"
    r"([0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}) UTC"
)
ANTIGRAVITY_QUOTA_OUTPUT_LIMIT = 4096
_NO_RESET = "1970-01-01 00:00"


def _utc_iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _unknown(measured_at: str | None, reason: QuotaUnknownReason) -> AntigravityQuotaSnapshot:
    return {
        "status": "unknown",
        "source": "antigravity_cli_usage",
        "scope": "account_model_group",
        "measured_at": measured_at,
        "groups": {},
        "reason": reason,
    }


def unavailable_antigravity_quota(reason: QuotaUnknownReason, *, measured_at: datetime) -> AntigravityQuotaSnapshot:
    if measured_at.utcoffset() is None:
        return _unknown(None, "invalid_observation_time")
    return _unknown(_utc_iso(measured_at), reason)


def parse_antigravity_quota(stdout: str, *, returncode: int, measured_at: datetime) -> AntigravityQuotaSnapshot:
    """Parse one complete, successful observation, using its timezone-aware sample time.

    Caller must bound capture and must never publish raw stdout/stderr.
    Quota belongs to an account's model group, not an individual model, task, or charge.
    """
    if measured_at.utcoffset() is None:
        return _unknown(None, "invalid_observation_time")
    observed_at = _utc_iso(measured_at)
    if returncode != 0:
        return _unknown(observed_at, "command_failed")
    if len(stdout) > ANTIGRAVITY_QUOTA_OUTPUT_LIMIT or not stdout.isascii():
        return _unknown(observed_at, "unrecognized_output")

    lines = stdout.strip(" \t\r\n").split("\n", maxsplit=5)
    if lines and lines[0].strip(" \t\r") == "Quota:":
        lines = lines[1:]
    if len(lines) != 4:
        return _unknown(observed_at, "unrecognized_output")
    groups: dict[QuotaGroup, dict[QuotaWindow, AntigravityQuotaWindow]] = {}
    for line in lines:
        match = _ROW.fullmatch(line.strip(" \t\r"))
        if match is None:
            return _unknown(observed_at, "unrecognized_output")
        group_label, window_label, remaining, reset = match.groups()
        windows = groups.setdefault(_GROUPS[group_label], {})
        window = _WINDOWS[window_label]
        percent = int(remaining)
        if window in windows or percent > 100:
            return _unknown(observed_at, "unrecognized_output")
        try:
            reset_at = (
                None if reset == _NO_RESET else _utc_iso(datetime.fromisoformat(reset).replace(tzinfo=timezone.utc))
            )
        except ValueError:
            return _unknown(observed_at, "unrecognized_output")
        windows[window] = {"remaining_percent": percent, "resets_at": reset_at}

    # Four unique pairs across precisely the supported two groups and two windows.
    return {
        "status": "observed",
        "source": "antigravity_cli_usage",
        "scope": "account_model_group",
        "measured_at": observed_at,
        "groups": groups,
        "reason": None,
    }
