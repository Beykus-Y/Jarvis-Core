from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy.updater import apply_adapter as apply  # noqa: E402
from deploy.updater import operator_entrypoint as operator  # noqa: E402
from deploy.updater.update_runner import RunnerPaths, UpdateVerificationError  # noqa: E402


def test_entrypoint_runs_verifier_and_reports_explicit_apply_stop(monkeypatch):
    release = SimpleNamespace(
        commit="a" * 40,
        artifact_id="jarvis.whl",
        artifact_sha256="b" * 64,
        approval_id="approval_12345678",
        approval_expires_at="2030-01-01T00:00:00Z",
        ci_run=SimpleNamespace(run_id=123, attempt=2),
    )
    calls = []

    class Verifier:
        def __init__(self, paths):
            calls.append(("init", paths))

        def verify(self, stage_id):
            calls.append(("verify", stage_id))
            return release

    monkeypatch.setattr(operator, "ReleaseVerifier", Verifier)
    paths = RunnerPaths(*(Path(f"/fixture/{name}") for name in range(7)))

    result = operator.verify_stage("stage-1", paths)

    assert calls == [("init", paths), ("verify", "stage-1")]
    assert result["status"] == "verified_dry_run"
    assert result["apply_enabled"] is False
    assert "trusted local maintenance capability" in result["stop_reason"]


def test_entrypoint_rejects_write_token_argument(monkeypatch, capsys):
    monkeypatch.setattr(operator, "_cli_paths", lambda: pytest.fail("must reject extra credentials first"))
    with pytest.raises(SystemExit) as error:
        operator.main(["stage-1", "--token", "ordinary-write-token"])
    assert error.value.code == 2
    assert "unrecognized arguments" in capsys.readouterr().err


def test_ordinary_write_token_is_rejected_by_maintenance_boundary(monkeypatch):
    class WriteOnlySource:
        requested_scopes = None

        def get_access_token(self, *, scopes):
            self.requested_scopes = scopes
            return "ordinary-write-token"

    class Response:
        status = 200

        @staticmethod
        def read(_limit):
            return json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "error": {"code": -32000, "message": "Insufficient scope: jarvis.maintenance is required"},
                }
            ).encode()

        @staticmethod
        def getheader(_name, _default=""):
            return "application/json"

    class Connection:
        def __init__(self, *_args, **_kwargs):
            pass

        def request(self, *_args, **_kwargs):
            pass

        @staticmethod
        def getresponse():
            return Response()

        @staticmethod
        def close():
            pass

    source = WriteOnlySource()
    monkeypatch.setattr(apply.http.client, "HTTPConnection", Connection)
    with pytest.raises(UpdateVerificationError, match="was rejected"):
        apply.FixedLocalMaintenanceControl(source).begin(timeout_seconds=1)
    assert source.requested_scopes == ("jarvis.read", "jarvis.maintenance")


def test_missing_disposable_marker_blocks_fixed_target_preflight(tmp_path, monkeypatch):
    disposable = tmp_path / "disposable"
    disposable.mkdir()
    root = tmp_path / "root"
    paths = apply.TargetPaths(
        release_root=root / "releases",
        current_link=root / "current",
        database=root / "state/db.sqlite",
        encryption_key=root / "state/key",
        service_config=root / "config/service.env",
        backup_root=root / "backups",
        journal_root=root / "journal",
        terminal_outbox=root / "outbox",
        disposable_root=disposable,
    )
    target = object.__new__(apply.FixedSystemApplyTarget)
    target.paths = paths
    target.owner_uid = 0
    target.systemd = SimpleNamespace(preflight=lambda: None)
    monkeypatch.setattr(apply.os, "geteuid", lambda: 0)

    with pytest.raises(apply.UpdateApplyDisabled, match="disposable-target assertion is missing"):
        target.preflight()


def test_cli_accepts_only_one_positional_stage_id():
    with pytest.raises(SystemExit) as error:
        operator.main(["stage-1", "--apply"])
    assert error.value.code == 2
