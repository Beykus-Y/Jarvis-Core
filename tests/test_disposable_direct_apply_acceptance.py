from __future__ import annotations

import json
import sys
import zipfile
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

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
    result = acceptance.run_acceptance(inputs, scenarios=("success", "forced_rollback"))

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


def test_ephemeral_stage_builder_binds_official_bundle_sha_and_one_shot_approval():
    bundle = b"fixture official candidate bundle bytes"
    inputs = consumer.ValidatedInputs(
        commit="a" * 40,
        producer_run_id=47522112123,
        producer_attempt=1,
        artifact_paths={},
        bundle_path=Path("/tmp/not-used.tar.zst"),
        bundle_sha256=__import__("hashlib").sha256(bundle).hexdigest(),
        scenario_stages={"success": "stage_success_0001"},
    )
    key = Ed25519PrivateKey.generate()

    members = acceptance._signed_stage_members(inputs, "success", bundle, key)

    manifest = json.loads(members["release-manifest.json"])
    approval = json.loads(members["approval-ticket.json"])
    public = key.public_key()
    public.verify(members["release-manifest.sig"], members["release-manifest.json"])
    public.verify(members["approval-ticket.sig"], members["approval-ticket.json"])
    assert members[manifest["artifact"]["id"]] == bundle
    assert manifest["artifact"]["sha256"] == inputs.bundle_sha256
    assert approval["run_attempt"] == inputs.producer_attempt
    assert approval["manifest_sha256"] == __import__("hashlib").sha256(members["release-manifest.json"]).hexdigest()


def test_stage_builder_rejects_bundle_digest_drift():
    inputs = consumer.ValidatedInputs(
        commit="a" * 40,
        producer_run_id=47522112123,
        producer_attempt=1,
        artifact_paths={},
        bundle_path=Path("/tmp/not-used.tar.zst"),
        bundle_sha256="0" * 64,
        scenario_stages={},
    )
    with pytest.raises(consumer.ConsumerInputError, match="bundle digest"):
        acceptance._signed_stage_members(inputs, "success", b"changed", Ed25519PrivateKey.generate())


def test_bootstrap_extracts_only_exact_offline_bundle_and_updater_members(tmp_path):
    app_zip = tmp_path / "app.zip"
    updater_zip = tmp_path / "updater.zip"
    commit = "a" * 40
    app_name = f"jarvis-core-offline-{commit}.tar.zst"
    runtime_name = f"jarvis-core-updater-runtime-{commit}.tar.zst"
    with zipfile.ZipFile(app_zip, "w") as archive:
        archive.writestr("candidate-evidence.json", b"{}")
        archive.writestr(app_name, b"verified app archive")
    with zipfile.ZipFile(updater_zip, "w") as archive:
        archive.writestr("updater-evidence.json", b"{}")
        archive.writestr(runtime_name, b"verified updater archive")
    inputs = consumer.ValidatedInputs(
        commit,
        47522112123,
        1,
        {"offline_bundle": app_zip, "updater_runtime": updater_zip},
        tmp_path / app_name,
        "b" * 64,
        {"success": "stage_success_0001"},
    )

    app_dir, updater_dir = tmp_path / "app", tmp_path / "updater"
    acceptance._extract_candidate_inputs(inputs, app_dir, updater_dir)

    assert {p.name for p in app_dir.iterdir()} == {"candidate-evidence.json", app_name}
    assert {p.name for p in updater_dir.iterdir()} == {"updater-evidence.json", runtime_name}
    assert (app_dir / app_name).read_bytes() == b"verified app archive"
    assert (updater_dir / runtime_name).read_bytes() == b"verified updater archive"


def test_installed_runtime_bootstrap_refuses_non_hosted_unprivileged_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("RUNNER_ENVIRONMENT", "github-hosted")
    inputs = consumer.ValidatedInputs("a" * 40, 123, 1, {}, tmp_path / "bundle", "b" * 64, {})

    with pytest.raises(consumer.ConsumerExecutionBlocked, match="disposable hosted runner"):
        acceptance.setup_installed_runtime(inputs, tmp_path)
    assert list(tmp_path.iterdir()) == []
