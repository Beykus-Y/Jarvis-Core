from datetime import datetime, timedelta, timezone

import pytest

from jarvis_core.agents.antigravity_quota import parse_antigravity_quota

MEASURED_AT = datetime(2026, 12, 7, 16, 36, tzinfo=timezone(timedelta(hours=7)))
ROWS = (
    "Gemini Models          Weekly Limit Remaining     100%  2026-12-14 09:35 UTC",
    "Gemini Models          Five Hour Limit Remaining  100%  2026-12-07 14:35 UTC",
    "Claude and GPT models  Weekly Limit Remaining     50%   2026-12-09 10:04 UTC",
    "Claude and GPT models  Five Hour Limit Remaining  100%  1970-01-01 00:00 UTC",
)
STDOUT = "\n".join(("Quota:", *ROWS, ""))


def test_observed_quota_groups_and_windows_are_distinct():
    assert parse_antigravity_quota(STDOUT, returncode=0, measured_at=MEASURED_AT) == {
        "status": "observed",
        "source": "antigravity_cli_usage",
        "scope": "account_model_group",
        "measured_at": "2026-12-07T09:36:00Z",
        "groups": {
            "gemini": {
                "weekly": {"remaining_percent": 100, "resets_at": "2026-12-14T09:35:00Z"},
                "rolling_5h": {"remaining_percent": 100, "resets_at": "2026-12-07T14:35:00Z"},
            },
            "claude_and_gpt": {
                "weekly": {"remaining_percent": 50, "resets_at": "2026-12-09T10:04:00Z"},
                "rolling_5h": {"remaining_percent": 100, "resets_at": None},
            },
        },
        "reason": None,
    }


def test_reordered_rows_crlf_and_known_zero_parse():
    output = "\r\n".join(("Quota:", *reversed(ROWS), "")).replace("50%", "0%")
    result = parse_antigravity_quota(output, returncode=0, measured_at=MEASURED_AT)
    assert result["status"] == "observed"
    assert result["groups"]["claude_and_gpt"]["weekly"]["remaining_percent"] == 0


@pytest.mark.parametrize(
    "output",
    [
        "",
        "\n".join(("Quota:", *ROWS[:3])),
        "\n".join(("Quota:", *ROWS[:3], ROWS[2])),
        STDOUT.replace("50%", "101%"),
        STDOUT.replace("50%", "-1%"),
        STDOUT.replace("50%", "50.0%"),
        STDOUT.replace("2026-12-14", "2026-02-30"),
        STDOUT.replace("14:35 UTC", "24:00 UTC"),
        STDOUT.replace("14:35 UTC", "14:35 GMT"),
        STDOUT.replace("Gemini Models", "Another Model Group"),
        STDOUT.replace("Weekly Limit Remaining", "Weekly Limit Used"),
        STDOUT.replace("Quota:", "Authentication required"),
        STDOUT + "\nextra diagnostic with sensitive text",
        STDOUT + " " * 4096,
    ],
)
def test_missing_duplicate_malformed_or_oversized_output_is_unknown(output):
    assert parse_antigravity_quota(output, returncode=0, measured_at=MEASURED_AT) == {
        "status": "unknown",
        "source": "antigravity_cli_usage",
        "scope": "account_model_group",
        "measured_at": "2026-12-07T09:36:00Z",
        "groups": {},
        "reason": "unrecognized_output",
    }


def test_nonzero_auth_or_command_failure_rejects_even_complete_block():
    result = parse_antigravity_quota(STDOUT, returncode=1, measured_at=MEASURED_AT)
    assert result["status"] == "unknown"
    assert result["groups"] == {}
    assert result["reason"] == "command_failed"


def test_rejects_naive_measurement_time_without_inventing_utc():
    result = parse_antigravity_quota(STDOUT, returncode=0, measured_at=MEASURED_AT.replace(tzinfo=None))
    assert result["status"] == "unknown"
    assert result["measured_at"] is None
    assert result["groups"] == {}
    assert result["reason"] == "invalid_observation_time"


def test_standalone_usage_known_rows_do_not_need_the_slash_command_heading():
    result = parse_antigravity_quota("\n".join(ROWS), returncode=0, measured_at=MEASURED_AT)
    assert result == parse_antigravity_quota(STDOUT, returncode=0, measured_at=MEASURED_AT)
