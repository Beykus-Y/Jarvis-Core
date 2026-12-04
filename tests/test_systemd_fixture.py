from __future__ import annotations

import pytest

from deploy.updater import systemd_fixture as fixture


def test_systemd_readiness_requires_systemd_pid1_and_a_responding_manager():
    fixture._validate_systemd_readiness("systemd", "systemd", "starting", True)
    fixture._validate_systemd_readiness("systemd", "systemd", "degraded", True)

    with pytest.raises(RuntimeError, match="PID 1 is not systemd"):
        fixture._validate_systemd_readiness("bash", "bash", "running", True)
    with pytest.raises(RuntimeError, match="manager is unavailable"):
        fixture._validate_systemd_readiness("systemd", "systemd", "starting", False)
    with pytest.raises(RuntimeError, match="manager is unavailable"):
        fixture._validate_systemd_readiness("systemd", "systemd", "offline", True)


def test_systemctl_operations_are_scoped_to_exact_fixture_units():
    unit = "jarvis-updater-fixture-123-1-a1b2c3d4-api"
    fixture._validate_systemctl_argv([fixture.SYSTEMCTL, "start", unit], {unit})
    fixture._validate_systemctl_argv(
        [fixture.SYSTEMCTL, "show", f"--property={fixture.UNIT_SHOW_PROPERTIES}", unit], {unit}
    )
    fixture._validate_systemctl_argv([fixture.SYSTEMCTL, "daemon-reload"], {unit})

    with pytest.raises(RuntimeError, match="outside its manager checks"):
        fixture._validate_systemctl_argv([fixture.SYSTEMCTL, "stop", "jarvis-core.service"], {unit})
    with pytest.raises(RuntimeError, match="outside its manager checks"):
        fixture._validate_systemctl_argv([fixture.SYSTEMCTL, "restart", unit], {unit})


def test_ci_package_candidate_gate_requires_a_real_job_under_jobs():
    assert fixture._has_package_candidate_job("jobs:\n  package-candidate:\n    runs-on: ubuntu-latest\n")
    assert not fixture._has_package_candidate_job("steps:\n  - name: package-candidate\n")
    assert not fixture._has_package_candidate_job("jobs:\n  package-smoke:\n    runs-on: ubuntu-latest\n")


def test_fixture_unit_wait_requires_every_owned_unit_to_be_active():
    units = {"api": "fixture-api", "worker": "fixture-worker"}
    assert fixture._wait_for_fixture_units(units, lambda _unit: True, timeout=0)
    assert not fixture._wait_for_fixture_units(units, lambda unit: unit == "fixture-api", timeout=0)
    assert not fixture._wait_for_fixture_units({}, lambda _unit: True, timeout=0)


def test_systemd_unit_health_requires_loaded_active_running_success_with_pid():
    healthy = {
        "LoadState": "loaded",
        "ActiveState": "active",
        "SubState": "running",
        "Result": "success",
        "ExecMainCode": "0",
        "ExecMainStatus": "0",
        "MainPID": "4321",
    }
    assert fixture._fixture_unit_state_is_healthy(healthy)
    assert fixture._systemd_properties("LoadState=loaded\nActiveState=active\n") == {
        "LoadState": "loaded",
        "ActiveState": "active",
    }
    for key, value in (("ActiveState", "failed"), ("Result", "exit-code"), ("MainPID", "0")):
        bad = {**healthy, key: value}
        assert not fixture._fixture_unit_state_is_healthy(bad)
    assert not fixture._fixture_unit_state_is_healthy({**healthy, "MainPID": "invalid"})


def test_fixture_import_requires_its_exact_checkout_root(monkeypatch, tmp_path):
    assert fixture._require_checkout_working_directory() == fixture.Path(__file__).resolve().parents[1]
    monkeypatch.chdir(tmp_path)
    with pytest.raises(RuntimeError, match="fixed test-only Git checkout root"):
        fixture._require_checkout_working_directory()
