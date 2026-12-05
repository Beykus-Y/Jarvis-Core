from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from deploy.updater import native_runtime_systemd_fixture as native_fixture
from deploy.updater import systemd_fixture as fixture


def test_systemd_readiness_requires_verified_api_when_manager_is_starting() -> None:
    assert fixture._validate_systemd_readiness("starting", pid1_is_systemd=True, manager_version="257")
    assert not fixture._validate_systemd_readiness("starting", pid1_is_systemd=False, manager_version="257")
    assert not fixture._validate_systemd_readiness("starting", pid1_is_systemd=True, manager_version="")


def test_systemd_readiness_accepts_operational_manager_states() -> None:
    for state in ("running", "degraded"):
        assert fixture._validate_systemd_readiness(state, pid1_is_systemd=False, manager_version="257")
        assert not fixture._validate_systemd_readiness(state, pid1_is_systemd=False, manager_version="")
    for state in ("offline", "maintenance", "stopping", "unknown"):
        assert not fixture._validate_systemd_readiness(state, pid1_is_systemd=True, manager_version="257")


def test_systemd_properties_require_each_fixture_unit_to_be_healthy() -> None:
    output = (
        "LoadState=loaded\nActiveState=active\nSubState=running\nResult=success\n"
        "ExecMainCode=0\nExecMainStatus=0\nMainPID=1234\n"
    )
    properties = fixture._systemd_properties(output)
    assert fixture._fixture_unit_state_is_healthy(properties)
    assert not fixture._fixture_unit_state_is_healthy({**properties, "SubState": "dead"})
    assert not fixture._fixture_unit_state_is_healthy({**properties, "MainPID": "0"})
    assert not fixture._fixture_unit_state_is_healthy({**properties, "Result": "exit-code"})


def test_unhealthy_unit_report_is_scoped_to_generated_fixture_units() -> None:
    units = {"api": "jarvis-updater-fixture-test-api", "worker": "jarvis-updater-fixture-test-worker"}
    healthy = {
        "LoadState": "loaded",
        "ActiveState": "active",
        "SubState": "running",
        "Result": "success",
        "ExecMainCode": "0",
        "ExecMainStatus": "0",
        "MainPID": "4321",
    }
    states = {"api": healthy, "worker": {**healthy, "MainPID": "0"}}
    assert fixture._unhealthy_fixture_unit_states(units, states) == {"worker": states["worker"]}


def test_native_runtime_systemd_fixture_refuses_nonfixture_unit_and_operations(monkeypatch) -> None:
    def unexpected_run(*_args, **_kwargs):
        raise AssertionError("systemctl must not run for rejected fixture arguments")

    monkeypatch.setattr(native_fixture.subprocess, "run", unexpected_run)
    with pytest.raises(RuntimeError, match="out-of-scope"):
        native_fixture._systemctl("start", "jarvis-core.service")
    with pytest.raises(RuntimeError, match="out-of-scope"):
        native_fixture._systemctl("restart", "jarvis-native-fence-fixture-test.service")


def test_native_runtime_fixture_uses_mcp_http_client_dependency() -> None:
    http_client = native_fixture._http_client_library()
    assert hasattr(http_client, "Client")
    assert hasattr(http_client, "HTTPError")


def test_native_runtime_fixture_readiness_uses_oauth_resource_metadata() -> None:
    base_url = "http://127.0.0.1:8765"

    class FakeHTTP:
        class HTTPError(Exception):
            pass

        @staticmethod
        def get(url: str, timeout: float):
            assert url == base_url + "/.well-known/oauth-protected-resource"
            assert timeout == 1
            return SimpleNamespace(
                status_code=200,
                json=lambda: {
                    "resource": base_url + "/mcp",
                    "authorization_servers": [base_url + "/"],
                },
            )

    assert native_fixture._oauth_metadata_probe(base_url, httpx=FakeHTTP) == (True, "status=200,metadata=valid")


def test_native_runtime_fixture_failure_diagnostic_excludes_unit_command_and_environment(monkeypatch) -> None:
    unit = native_fixture.UNIT_PREFIX + "fixture-test"
    output = (
        "LoadState=loaded\nActiveState=active\nSubState=running\nResult=success\nMainPID=1234\n"
        "ExecStart=/tmp/fixture --token sensitive-fixture-token\n"
        "Environment=JARVIS_OAUTH_PASSWORD_HASH=sensitive-fixture-password\n"
    )

    def fake_run(argv, **_kwargs):
        assert argv[0] == native_fixture.SYSTEMCTL
        assert argv[1] == "show"
        assert argv[2] == ("--property=LoadState,ActiveState,SubState,Result,ExecMainCode,ExecMainStatus,MainPID")
        assert argv[3] == unit
        return SimpleNamespace(returncode=0, stdout=output)

    monkeypatch.setattr(native_fixture.subprocess, "run", fake_run)
    diagnostic = native_fixture._safe_unit_state(unit)
    assert diagnostic == "LoadState=loaded,ActiveState=active,SubState=running,Result=success,MainPID=1234"
    assert "sensitive-fixture" not in diagnostic
