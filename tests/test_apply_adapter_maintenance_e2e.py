from __future__ import annotations

import asyncio
import runpy
import sqlite3
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))
from deploy.updater import apply_adapter as apply  # noqa: E402
from deploy.updater.update_runner import ReplayLedger, UpdateVerificationError  # noqa: E402

# Reuse the current-DEV disposable OAuth process fixture without importing it
# as another pytest module. It starts only loopback processes and temporary DBs.
_RUNNER_TESTS = runpy.run_path(str(Path(__file__).with_name("test_update_runner.py")))
CurrentDevProcessStack = _RUNNER_TESTS["CurrentDevProcessStack"]
_SIGNED_STAGE_FIXTURE = _RUNNER_TESTS["signed_stage"]


@pytest.fixture
def signed_stage(tmp_path):
    return _SIGNED_STAGE_FIXTURE._fixture_function(tmp_path)


class FixtureMaintenanceTokenFactory:
    """Test-only OAuth factory; issue and cache the token before the drain."""

    SCOPES = ("jarvis.read", "jarvis.maintenance")

    def __init__(self, stack):
        self.stack = stack
        self.token = None

    def prime(self):
        self.token = asyncio.run(self.stack._authenticate_and_ping(" ".join(self.SCOPES)))

    def get_access_token(self, *, scopes):
        assert scopes == self.SCOPES
        assert self.token is not None
        return self.token


class StaticTokenSource:
    def __init__(self, token):
        self.token = token

    def get_access_token(self, *, scopes):
        assert scopes == FixtureMaintenanceTokenFactory.SCOPES
        return self.token


def _route_adapter_to_fixture(monkeypatch, stack):
    # The production control client stays pinned to loopback. Only its port is
    # redirected to the dynamically assigned port of this isolated fixture.
    monkeypatch.setattr(apply, "MCP_PORT", stack.port)


def _adapter_for(stage, target):
    verifier, _release_dir, paths, _ci_client = stage
    return apply.ApplyAdapter(
        verifier,
        ReplayLedger(paths.approval_state_root, owner_uid=paths.expected_root_uid),
        target,
        enabled=True,
        disposable_target_confirmed=True,
    )


def test_real_mcp_drain_response_exposes_apply_adapter_schema_gap(tmp_path, monkeypatch):
    with CurrentDevProcessStack(tmp_path / "maintenance-schema") as stack:
        _route_adapter_to_fixture(monkeypatch, stack)
        token_factory = FixtureMaintenanceTokenFactory(stack)
        token_factory.prime()
        control = apply.FixedLocalMaintenanceControl(token_factory)

        initial = control.status()
        assert initial.mode == "normal"
        raw_drain = asyncio.run(
            stack._rpc_tool_call(
                token_factory.get_access_token(scopes=FixtureMaintenanceTokenFactory.SCOPES),
                "begin_maintenance",
                {"timeout_seconds": 5},
            )
        )["result"]["structuredContent"]
        assert raw_drain["mode"] == "health_only" and raw_drain["state"] == "health_only"
        # Runtime has actually completed the drain, but the adapter's parser
        # accepts only observed/unknown/error in its state field.
        with pytest.raises(UpdateVerificationError, match="maintenance status is malformed"):
            control._state(raw_drain)

        fenced = control.status()
        assert fenced.mode == "health_only"
        assert fenced.generation > initial.generation
        assert fenced.active_tasks_known and fenced.active == 0
        assert fenced.accepting_work is False
        # The same parser also rejects the legitimate post-resume state value.
        with pytest.raises(UpdateVerificationError, match="maintenance status is malformed"):
            control.resume(generation=fenced.generation)
        assert control.status().mode == "normal"


def test_ordinary_jarvis_write_token_cannot_begin_real_maintenance(tmp_path, monkeypatch):
    with CurrentDevProcessStack(tmp_path / "maintenance-write-denial") as stack:
        _route_adapter_to_fixture(monkeypatch, stack)
        write_token = asyncio.run(stack._authenticate_and_ping("jarvis.read jarvis.write"))
        control = apply.FixedLocalMaintenanceControl(StaticTokenSource(write_token))

        with pytest.raises(UpdateVerificationError):
            control.begin(timeout_seconds=5)

        assert control.status().mode == "normal"


class UnknownFenceTarget:
    def __init__(self, control):
        self.control = control
        self.backup_count = 0
        self.restore_count = 0
        self.outcomes = []

    @contextmanager
    def apply_lock(self):
        yield

    def preflight(self):
        pass

    def initial_release(self):
        return "b" * 40

    def status(self):
        return self.control.status()

    def record_outcome(self, outcome):
        self.outcomes.append(outcome)

    def backup(self, _update_id):
        self.backup_count += 1
        raise AssertionError("backup must not run when the real fence is unknown")

    def restore(self, _previous_commit, _backup):
        self.restore_count += 1
        raise AssertionError("database restore must not run when the real fence is unknown")


def test_apply_adapter_stops_without_restore_when_real_mcp_fence_is_unknown(signed_stage, tmp_path, monkeypatch):
    app_root = tmp_path / "maintenance-unknown-fence"
    with CurrentDevProcessStack(app_root) as stack:
        _route_adapter_to_fixture(monkeypatch, stack)
        token_factory = FixtureMaintenanceTokenFactory(stack)
        token_factory.prime()
        sidecar = stack.data_dir / "maintenance.sqlite3"
        with sqlite3.connect(sidecar) as db:
            db.execute("UPDATE maintenance_state SET mode='corrupt' WHERE singleton=1")

        observed = asyncio.run(stack._rpc_tool_call(stack.access_token, "get_maintenance_status"))
        state = observed["result"]["structuredContent"]
        assert state["mode"] == "unknown" and state["state"] == "unavailable"

        target = UnknownFenceTarget(apply.FixedLocalMaintenanceControl(token_factory))
        result = _adapter_for(signed_stage, target).apply("fixture-001")

        assert result.status == "manual_recovery"
        assert result.rollback == "not_attempted"
        assert target.backup_count == target.restore_count == 0
        assert len(target.outcomes) == 1
