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
            "schema_version": 1,
            "update_id": update_id,
            "commit": inputs.commit,
            "status": acceptance.EXPECTED[selected],
            "timestamps": {"started_at": "2026-01-01T00:00:00.000000Z", "completed_at": "2026-01-01T00:00:01.000000Z"},
            "health": {"database": True, "api": True, "mcp": True, "supervisor": True, "worker": True},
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
            "schema_version": 1,
            "commit": inputs.commit,
            "status": acceptance.EXPECTED[scenario],
            "timestamps": {"started_at": "2026-01-01T00:00:00.000000Z", "completed_at": "2026-01-01T00:00:01.000000Z"},
            "health": {"database": True, "api": True, "mcp": True, "supervisor": True, "worker": True},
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


def test_cli_entrypoint_runs_rollback_then_success_and_verifies_recovery(tmp_path, monkeypatch, capsys):
    import os
    import sqlite3
    import types

    commit = "a" * 40
    inputs = consumer.ValidatedInputs(commit, 47522112123, 1, {}, tmp_path / "bundle", "b" * 64, {})
    outbox = tmp_path / "outbox"
    outbox.mkdir()
    releases = tmp_path / "releases"
    releases.mkdir()
    baseline = releases / ("c" * 40)
    baseline.mkdir()
    active = tmp_path / "current"
    active.symlink_to(baseline)
    database = tmp_path / "jarvis.db"
    with sqlite3.connect(database) as db:
        db.execute("CREATE TABLE direct_apply_canary (singleton INTEGER PRIMARY KEY, value TEXT NOT NULL)")
    monkeypatch.setattr(acceptance, "OUTBOX", outbox)
    monkeypatch.setattr(acceptance, "APP_RELEASE_ROOT", releases)
    monkeypatch.setattr(acceptance, "APP_CURRENT", active)
    monkeypatch.setattr(acceptance, "APP_DATABASE", database)

    class Fixture:
        @staticmethod
        def _clear_tree(path):
            import shutil

            shutil.rmtree(path, ignore_errors=True)

    fixture = Fixture()
    monkeypatch.setattr(acceptance, "_preflight_disposable", lambda _inputs: fixture)
    monkeypatch.setattr(acceptance.consumer, "validate_inputs", lambda *_args, **_kwargs: inputs)
    monkeypatch.setenv("GITHUB_TOKEN", "short-lived-job-token")
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))

    class Callback:
        url = "http://127.0.0.1:9000/update-terminal"
        secret = "fixture-webhook-secret"

        def __init__(self):
            self.deliveries = {}

        def wait_for(self, update_id, status):
            delivery = self.deliveries[update_id]
            assert delivery["data"]["status"] == status
            return delivery

        def close(self):
            pass

    callback_holder = []

    def setup(_inputs, _workspace, token, *, fixture):
        assert token == "short-lived-job-token"
        assert "GITHUB_TOKEN" not in os.environ
        return fixture, releases / commit, baseline, "maintenance-token"

    canary_holder = []

    def seed_canary():
        value = "baseline-canary"
        with sqlite3.connect(database) as db:
            db.execute("INSERT OR REPLACE INTO direct_apply_canary VALUES (1, ?)", (value,))
        canary_holder.append(value)
        return value

    monkeypatch.setattr(acceptance, "_seed_sqlite_canary", seed_canary)
    monkeypatch.setattr(acceptance, "setup_installed_runtime", setup)
    monkeypatch.setattr(
        acceptance, "_TerminalCallback", lambda: callback_holder.append(Callback()) or callback_holder[-1]
    )
    monkeypatch.setattr(acceptance, "_mint_oauth_access_token", lambda *_args: "subscription-token")
    monkeypatch.setattr(acceptance, "_subscribe_terminal", lambda *_args: None)

    class Fault:
        def __init__(self):
            self.waited = False
            self.thread = types.SimpleNamespace(is_alive=lambda: False, join=lambda **_kwargs: None)

        def wait(self):
            self.waited = True

    fault = Fault()
    monkeypatch.setattr(acceptance, "arm_forced_health_failure", lambda _commit: fault)
    monkeypatch.setattr(acceptance, "_cleanup_disposable", lambda *_args: None)
    calls = []

    def apply(actual, scenario):
        assert actual is inputs
        calls.append(scenario)
        status = acceptance.EXPECTED[scenario]
        update_id = f"fixture_{scenario}_001"
        if scenario == "forced_rollback":
            candidate = releases / commit
            candidate.mkdir()
            with sqlite3.connect(database) as db:
                db.execute("INSERT OR REPLACE INTO direct_apply_canary VALUES (1, 'mutated')")
                db.execute("UPDATE direct_apply_canary SET value=? WHERE singleton=1", (canary_holder[0],))
        else:
            (releases / commit).mkdir(exist_ok=True)
            active.unlink()
            active.symlink_to(releases / commit)
        record = {
            "schema_version": 1,
            "update_id": update_id,
            "commit": commit,
            "status": status,
            "timestamps": {
                "started_at": "2026-01-01T00:00:00.000000Z",
                "completed_at": "2026-01-01T00:00:01.000000Z",
            },
            "health": {"database": True, "api": True, "mcp": True, "supervisor": True, "worker": True},
            "rollback": "completed" if scenario == "forced_rollback" else "not_needed",
        }
        (outbox / f"{update_id}.json").write_text(json.dumps(record), encoding="utf-8")
        callback_holder[0].deliveries[update_id] = {
            "data": {key: value for key, value in record.items() if key != "schema_version"}
        }
        return {"status": status, "commit": commit, "rollback": record["rollback"]}

    monkeypatch.setattr(consumer, "apply_scenario", apply)
    exit_code = acceptance.main(
        [
            "--offline-bundle-zip",
            str(tmp_path / "offline.zip"),
            "--updater-runtime-zip",
            str(tmp_path / "runtime.zip"),
            "--candidate-metadata-zip",
            str(tmp_path / "metadata.zip"),
        ]
    )

    assert exit_code == 0
    assert calls == ["forced_rollback", "success"]
    assert fault.waited
    assert active.resolve() == (releases / commit).resolve()
    with sqlite3.connect(f"file:{database}?mode=ro", uri=True) as db:
        assert db.execute("SELECT value FROM direct_apply_canary WHERE singleton=1").fetchone() == ("baseline-canary",)
    assert {item["data"]["status"] for item in callback_holder[0].deliveries.values()} == {"rolled_back", "succeeded"}
    assert json.loads(capsys.readouterr().out)["status"] == "passed"


def test_systemd_guard_accepts_running_and_degraded_only_with_manager_api():
    from types import SimpleNamespace

    for state, exit_code in (("running", 0), ("degraded", 1)):
        probe = acceptance._validate_systemd_manager_probe(
            SimpleNamespace(stdout=state + "\n", returncode=exit_code),
            SimpleNamespace(stdout="257\n", returncode=0),
        )
        assert probe == {"state": state, "manager_api": "reachable", "manager_version": "257"}

    for state, exit_code in (("starting", 0), ("offline", 1), ("unknown", 1)):
        assert (
            acceptance._validate_systemd_manager_probe(
                SimpleNamespace(stdout=state + "\n", returncode=exit_code),
                SimpleNamespace(stdout="257\n", returncode=0),
            )
            is None
        )

    assert (
        acceptance._validate_systemd_manager_probe(
            SimpleNamespace(stdout="degraded\n", returncode=1),
            SimpleNamespace(stdout="", returncode=1),
        )
        is None
    )
