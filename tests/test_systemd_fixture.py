from __future__ import annotations

import sys
from pathlib import Path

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
