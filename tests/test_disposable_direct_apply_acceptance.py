from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".github/scripts"))
sys.path.insert(0, str(ROOT / "tests"))

import direct_updater_consumer as consumer  # noqa: E402
import disposable_direct_apply_acceptance as acceptance  # noqa: E402


def test_direct_apply_acceptance_checks_both_cli_results_and_durable_outcomes(tmp_path, monkeypatch):
    monkeypatch.setattr(acceptance, "OUTBOX", tmp_path)
    inputs = consumer.ValidatedInputs(
        "a" * 40,
        123,
        1,
        {},
        tmp_path / "candidate.tar.zst",
        "b" * 64,
        {"success": "stage_success_0001", "forced_rollback": "stage_rollback_0001"},
    )
    calls = []

    def invoke(actual, selected):
        assert actual is inputs
        calls.append(selected)
        update_id = f"fixture_{selected}_0001"
        record = {
            "update_id": update_id,
            "commit": inputs.commit,
            "status": acceptance.EXPECTED[selected],
            "rollback": "completed" if selected == "forced_rollback" else "not_needed",
        }
        (tmp_path / f"{update_id}.json").write_text(json.dumps(record), encoding="utf-8")
        return {"status": acceptance.EXPECTED[selected], "commit": inputs.commit, "rollback": record["rollback"]}

    monkeypatch.setattr(consumer, "apply_scenario", invoke)
    result = acceptance.run_acceptance(inputs)

    assert calls == ["success", "forced_rollback"]
    assert result == {
        "success": {
            "cli_status": "succeeded",
            "commit": inputs.commit,
            "rollback": "not_needed",
            "terminal_update_id": "fixture_success_0001",
        },
        "forced_rollback": {
            "cli_status": "rolled_back",
            "commit": inputs.commit,
            "rollback": "completed",
            "terminal_update_id": "fixture_forced_rollback_0001",
        },
    }


def test_acceptance_rejects_duplicate_matching_terminal_outcomes(tmp_path, monkeypatch):
    monkeypatch.setattr(acceptance, "OUTBOX", tmp_path)
    inputs = consumer.ValidatedInputs("a" * 40, 123, 1, {}, tmp_path / "bundle", "b" * 64, {})

    def invoke(_inputs, scenario):
        outcome = {
            "commit": inputs.commit,
            "status": acceptance.EXPECTED[scenario],
            "rollback": "not_needed" if scenario == "success" else "completed",
        }
        for suffix in ("a", "b"):
            record = {"update_id": f"fixture_{scenario}_{suffix}0000", **outcome}
            (tmp_path / f"{record['update_id']}.json").write_text(json.dumps(record), encoding="utf-8")
        return {"status": acceptance.EXPECTED[scenario], "commit": inputs.commit}

    monkeypatch.setattr(consumer, "apply_scenario", invoke)
    with pytest.raises(consumer.ConsumerExecutionBlocked, match="exactly one"):
        acceptance.run_acceptance(inputs)
