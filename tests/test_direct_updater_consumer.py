from __future__ import annotations

import json
import sys
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github/scripts"))

import direct_updater_consumer as consumer  # noqa: E402

FIXTURE = Path(__file__).parent / "fixtures/producer-consumer-a150781.json"


def test_consumer_fixture_pins_one_completed_exact_producer_and_artifact_set():
    evidence = consumer._read_json(FIXTURE)
    assert evidence["producer"] == {
        "id": consumer.EXPECTED_RUN_ID,
        "attempt": consumer.EXPECTED_ATTEMPT,
        "repository": consumer.EXPECTED_REPOSITORY,
        "sha": consumer.EXPECTED_SHA,
        "status": "completed",
        "conclusion": "success",
    }
    assert {job["name"] for job in evidence["jobs"]} == consumer.EXPECTED_JOBS
    assert set(evidence["artifacts"]) == set(consumer.EXPECTED_ARTIFACTS)
    for role, pins in consumer.EXPECTED_ARTIFACTS.items():
        actual = evidence["artifacts"][role]
        assert actual["id"] == pins["id"]
        assert actual["zip_sha256"] == pins["zip_sha256"]
        assert actual["expires_at"] == pins["expires_at"]
        assert actual["workflow_run"] == {
            "id": consumer.EXPECTED_RUN_ID,
            "head_sha": consumer.EXPECTED_SHA,
        }


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda doc: doc["producer"].update(attempt=2), "exact-pin fixture"),
        (lambda doc: doc["producer"].update(sha="f" * 40), "exact-pin fixture"),
        (lambda doc: doc["jobs"].pop(), "exact-pin fixture"),
        (lambda doc: doc["artifacts"]["offline_bundle"].update(id=1), "exact-pin fixture"),
        (lambda doc: doc["artifacts"]["offline_bundle"].update(expired=True), "exact-pin fixture"),
    ],
)
def test_mutated_external_snapshot_is_not_accepted_as_the_reviewed_pin(tmp_path, mutate, message):
    document = json.loads(FIXTURE.read_text())
    mutate(document)
    changed = tmp_path / "changed.json"
    changed.write_text(json.dumps(document))
    with pytest.raises(consumer.ConsumerInputError, match=message):
        consumer.validate_inputs(changed, {})


def test_zip_member_reader_accepts_bounded_expected_members():
    from io import BytesIO

    stream = BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("candidate-evidence.json", b"{}")
    with zipfile.ZipFile(BytesIO(stream.getvalue())) as archive:
        assert consumer._archive_bytes(archive, {"candidate-evidence.json"}) == {"candidate-evidence.json": b"{}"}


@pytest.mark.parametrize("name", ["../escape", "/absolute", "dir\\escape", "./dot"])
def test_zip_member_reader_rejects_unsafe_paths(name):
    from io import BytesIO

    stream = BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr(name, b"x")
    with (
        zipfile.ZipFile(BytesIO(stream.getvalue())) as archive,
        pytest.raises(consumer.ConsumerInputError, match="unsafe or duplicate"),
    ):
        consumer._archive_bytes(archive, {name})


def test_zip_member_reader_rejects_unexpected_files_and_unbounded_expansion():
    from io import BytesIO

    stream = BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("unexpected", b"x")
    with (
        zipfile.ZipFile(BytesIO(stream.getvalue())) as archive,
        pytest.raises(consumer.ConsumerInputError, match="missing or unexpected"),
    ):
        consumer._archive_bytes(archive, {"expected"})

    stream = BytesIO()
    with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("large", b"x" * (consumer.MAX_MEMBER_BYTES + 1))
    with (
        zipfile.ZipFile(BytesIO(stream.getvalue())) as archive,
        pytest.raises(consumer.ConsumerInputError, match="unsafe or duplicate"),
    ):
        consumer._archive_bytes(archive, {"large"})


@pytest.mark.parametrize("scenario", ["success", "forced_rollback"])
def test_apply_invokes_only_the_selected_fixed_installed_scenario(tmp_path, monkeypatch, scenario):
    cli = tmp_path / "releases" / consumer.EXPECTED_SHA / ".venv/bin/jarvis-core-update"
    cli.parent.mkdir(parents=True)
    cli.write_text("fixture executable")
    cli.chmod(0o500)
    monkeypatch.setattr(consumer, "UPDATER_CLI_ROOT", tmp_path / "releases")
    monkeypatch.setattr(consumer.os, "geteuid", lambda: 0)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("RUNNER_ENVIRONMENT", "github-hosted")
    calls = []

    class Completed:
        returncode = 0
        stdout = json.dumps({"status": consumer.SCENARIO_STATUS[scenario]})

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        return Completed()

    monkeypatch.setattr(consumer.subprocess, "run", fake_run)
    inputs = consumer.ValidatedInputs(
        consumer.EXPECTED_SHA,
        consumer.EXPECTED_RUN_ID,
        consumer.EXPECTED_ATTEMPT,
        {},
        tmp_path / "candidate.tar.zst",
        "a" * 64,
        {"success": "stage_success_0001", "forced_rollback": "stage_rollback_0001"},
    )

    result = consumer.apply_scenario(inputs, scenario)

    assert result["status"] == consumer.SCENARIO_STATUS[scenario]
    assert len(calls) == 1
    assert calls[0][0] == [str(cli), "--apply", inputs.scenario_stages[scenario]]
    assert calls[0][1]["timeout"] == 240


def test_apply_refuses_non_root_before_cli_invocation(tmp_path, monkeypatch):
    monkeypatch.setattr(consumer.os, "geteuid", lambda: 1000)
    with pytest.raises(consumer.ConsumerExecutionBlocked, match="requires root"):
        consumer.apply_scenario(
            consumer.ValidatedInputs(
                consumer.EXPECTED_SHA,
                consumer.EXPECTED_RUN_ID,
                consumer.EXPECTED_ATTEMPT,
                {},
                tmp_path / "candidate.tar.zst",
                "a" * 64,
                {"success": "stage_success_0001", "forced_rollback": "stage_rollback_0001"},
            ),
            "success",
        )
