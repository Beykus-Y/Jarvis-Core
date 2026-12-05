"""Run the already prepared owner apply stages through the installed CLI.

This is test-only glue for a disposable GitHub-hosted Ubuntu systemd runner.
It deliberately delegates exact producer/artifact preflight to
``direct_updater_consumer`` and never substitutes an adapter or fake CI client.
The runner setup must already have installed the exact app/updater artifacts,
provisioned temporary root-owned config/tokens/owner key, and staged two
independently signed one-shot approvals. No part of this file is packaged.
"""

from __future__ import annotations

import argparse
import json
import stat
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".github/scripts"))

import direct_updater_consumer as consumer  # noqa: E402

OUTBOX = Path("/var/lib/jarvis-core-updater/update-outbox")
EXPECTED = {"success": "succeeded", "forced_rollback": "rolled_back"}


def _outcomes() -> dict[str, dict[str, Any]]:
    if OUTBOX.is_symlink() or not OUTBOX.is_dir():
        raise consumer.ConsumerExecutionBlocked("fixed terminal outbox is unavailable")
    result: dict[str, dict[str, Any]] = {}
    for path in OUTBOX.glob("*.json"):
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_size > 8192:
            raise consumer.ConsumerExecutionBlocked("terminal outbox contains an unsafe record")
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise consumer.ConsumerExecutionBlocked("terminal outbox record is invalid") from exc
        if not isinstance(record, dict) or record.get("update_id") != path.stem:
            raise consumer.ConsumerExecutionBlocked("terminal outbox record does not match its stable id")
        result[path.name] = record
    return result


def run_acceptance(inputs: consumer.ValidatedInputs) -> dict[str, Any]:
    """Invoke the installed production CLI for success and forced rollback."""
    before = _outcomes()
    observed: dict[str, dict[str, Any]] = {}
    for scenario, expected in EXPECTED.items():
        result = consumer.apply_scenario(inputs, scenario)
        if result.get("status") != expected or result.get("commit") != inputs.commit:
            raise consumer.ConsumerExecutionBlocked(f"installed CLI returned an unexpected {scenario} result")
        after = _outcomes()
        new_records = {name: item for name, item in after.items() if name not in before}
        matching = [
            item
            for item in new_records.values()
            if item.get("commit") == inputs.commit and item.get("status") == expected
        ]
        if len(matching) != 1:
            raise consumer.ConsumerExecutionBlocked(
                f"{scenario} did not create exactly one matching durable terminal outcome"
            )
        outcome = matching[0]
        if scenario == "forced_rollback" and outcome.get("rollback") != "completed":
            raise consumer.ConsumerExecutionBlocked("forced rollback did not restore the recorded backup")
        if scenario == "success" and outcome.get("rollback") != "not_needed":
            raise consumer.ConsumerExecutionBlocked("successful apply reported an unexpected rollback")
        observed[scenario] = {
            "cli_status": result["status"],
            "commit": result["commit"],
            "rollback": result.get("rollback"),
            "terminal_update_id": outcome["update_id"],
        }
        before = after
    return observed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run prepared direct-apply cases on a disposable runner.")
    parser.add_argument("--evidence", type=Path, default=consumer.PIN_FILE)
    parser.add_argument("--offline-bundle-zip", type=Path, required=True)
    parser.add_argument("--updater-runtime-zip", type=Path, required=True)
    parser.add_argument("--candidate-metadata-zip", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        # Keep the fixed-source/runner checks and the actual subprocess invocation
        # in the established consumer. This script only checks native outcomes.
        validated = consumer.validate_inputs(
            args.evidence,
            {
                "offline_bundle": args.offline_bundle_zip,
                "updater_runtime": args.updater_runtime_zip,
                "candidate_metadata": args.candidate_metadata_zip,
            },
        )
        results = run_acceptance(validated)
        print(json.dumps({"status": "passed", "scenarios": results}, sort_keys=True))
        return 0
    except (consumer.ConsumerInputError, consumer.ConsumerExecutionBlocked, OSError) as exc:
        print(json.dumps({"status": "blocked", "reason": str(exc)}, sort_keys=True), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
