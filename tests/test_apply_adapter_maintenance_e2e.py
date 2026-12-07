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


def test_fixed_local_control_normalizes_only_valid_transition_responses(tmp_path, monkeypatch):
    with CurrentDevProcessStack(tmp_path / "maintenance-schema") as stack:
        _route_adapter_to_fixture(monkeypatch, stack)
        token_factory = FixtureMaintenanceTokenFactory(stack)
        token_factory.prime()
        control = apply.FixedLocalMaintenanceControl(token_factory)

        initial = control.status()
        assert initial.mode == "normal"
        drained = control.begin(timeout_seconds=5)
        assert drained.mode == "health_only" and drained.state == "observed"
        fenced = control.status()
        assert fenced.mode == "health_only"
        assert fenced.generation == drained.generation > initial.generation
        assert fenced.active_tasks_known and fenced.active == 0
        assert fenced.accepting_work is False
        resumed = control.resume(generation=fenced.generation)
        assert resumed.mode == "normal" and resumed.state == "observed"
        assert resumed.generation > fenced.generation
        assert control.status().mode == "normal"


@pytest.mark.parametrize(
    ("updates", "generation_after"),
    [
        ({"state": "observed"}, None),
        ({"mode": "draining"}, None),
        ({"active": None}, None),
        ({"generation": 5}, 5),
        ({"accepting_work": False}, 5),
    ],
)
def test_transition_parser_rejects_mismatch_or_untrusted_evidence(updates, generation_after):
    raw = {
        "mode": "normal",
        "generation": 6,
        "active": 0,
        "active_tasks_known": True,
        "accepting_work": True,
        "state": "normal",
    }
    raw.update(updates)
    with pytest.raises(UpdateVerificationError):
        apply.FixedLocalMaintenanceControl._transition_state(
            raw,
            mode="normal",
            state="normal",
            generation_after=generation_after,
        )


@pytest.mark.parametrize(
    "updates",
    [
        {"state": "observed"},
        {"mode": "draining"},
        {"active": 1},
        {"active_tasks_known": False},
        {"accepting_work": True},
        {"generation": 0},
    ],
)
def test_drain_transition_requires_exact_closed_zero_active_evidence(updates):
    raw = {
        "mode": "health_only",
        "generation": 5,
        "active": 0,
        "active_tasks_known": True,
        "accepting_work": False,
        "state": "health_only",
    }
    raw.update(updates)
    with pytest.raises(UpdateVerificationError):
        apply.FixedLocalMaintenanceControl._transition_state(raw, mode="health_only", state="health_only")


def test_ordinary_jarvis_write_token_cannot_begin_real_maintenance(tmp_path, monkeypatch):
    with CurrentDevProcessStack(tmp_path / "maintenance-write-denial") as stack:
        _route_adapter_to_fixture(monkeypatch, stack)
        write_token = asyncio.run(stack._authenticate_and_ping("jarvis.read jarvis.write"))
        control = apply.FixedLocalMaintenanceControl(StaticTokenSource(write_token))

        with pytest.raises(UpdateVerificationError):
            control.begin(timeout_seconds=5)

        assert control.status().mode == "normal"


class MCPApplyTargetFixture:
    """SQLite transaction target with a real process-backed maintenance control."""

    def __init__(self, root, stack, token_source):
        self.root = root
        self.stack = stack
        self.control = apply.FixedLocalMaintenanceControl(token_source)
        self.current_commit = "b" * 40
        self.progress = []
        self.health_generation = None
        self.outcomes = []

    @contextmanager
    def apply_lock(self):
        yield

    def preflight(self):
        assert self.root.is_dir()
        assert self.stack.data_dir.is_relative_to(self.root.parent)

    def initial_release(self):
        return self.current_commit

    def status(self):
        return self.control.status()

    def begin_drain(self, timeout_seconds):
        return self.control.begin(timeout_seconds=timeout_seconds)

    def record_progress(self, release, phase, generation, backup_id):
        self.progress.append((phase, generation, backup_id))

    def stop_services(self):
        # The MCP/supervisor/worker are disposable child processes, not systemd units.
        self.stack.assert_alive()

    def backup(self, update_id):
        path = self.root / f"{update_id}.sqlite3"
        with sqlite3.connect(self.stack.database_path) as source, sqlite3.connect(path) as target:
            source.backup(target)
        return path

    def install(self, release):
        return self.root / release.commit

    def switch(self, commit):
        with sqlite3.connect(self.stack.database_path) as db:
            db.execute("UPDATE p0_apply_adapter_fixture SET release=?", (commit,))
        self.current_commit = commit

    def start_services(self):
        self.stack.assert_alive()

    def health(self, generation):
        self.stack.assert_alive()
        api_ok, mcp_ok = self.control.authenticated_health()
        state = self.control.status()
        with sqlite3.connect(self.stack.database_path) as db:
            db_ok = db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            db_ok &= db.execute("SELECT release FROM p0_apply_adapter_fixture").fetchone()[0] == self.current_commit
        self.health_generation = (generation, state)
        held = (
            state.mode == "health_only"
            and state.generation == generation
            and state.active_tasks_known
            and state.active == 0
            and state.accepting_work is False
        )
        return apply.ApplyHealth(
            database=db_ok,
            api=api_ok,
            mcp=mcp_ok,
            supervisor=self.stack.processes["supervisor"].poll() is None,
            worker=self.stack.processes["worker"].poll() is None,
            fence_held=held,
        )

    def restore(self, previous_commit, backup):
        state = self.control.status()
        assert state.mode == "health_only" and state.active_tasks_known and state.active == 0
        with sqlite3.connect(backup) as source, sqlite3.connect(self.stack.database_path) as target:
            source.backup(target)
        self.current_commit = previous_commit

    def resume(self, generation):
        return self.control.resume(generation=generation)

    def record_outcome(self, outcome):
        self.outcomes.append(outcome)


def test_apply_adapter_completes_through_real_gate_with_temporary_sqlite(signed_stage, tmp_path, monkeypatch):
    app_root = tmp_path / "apply-real-gate"
    with CurrentDevProcessStack(app_root) as stack:
        _route_adapter_to_fixture(monkeypatch, stack)
        with sqlite3.connect(stack.database_path) as db:
            db.execute("CREATE TABLE p0_apply_adapter_fixture (release TEXT NOT NULL)")
            db.execute("INSERT INTO p0_apply_adapter_fixture VALUES (?)", ("b" * 40,))
        token_factory = FixtureMaintenanceTokenFactory(stack)
        token_factory.prime()
        target_root = tmp_path / "apply-target"
        target_root.mkdir(mode=0o700)
        target = MCPApplyTargetFixture(target_root, stack, token_factory)

        result = _adapter_for(signed_stage, target).apply("fixture-001")

        assert result.status == "succeeded"
        phase, generation, _backup_id = next(p for p in target.progress if p[0] == "health_only")
        assert phase == "health_only"
        assert target.health_generation[0] == generation
        observed_fence = target.health_generation[1]
        assert observed_fence.mode == "health_only" and observed_fence.generation == generation
        assert observed_fence.active_tasks_known and observed_fence.active == 0
        assert observed_fence.accepting_work is False
        assert target.control.status().mode == "normal"
        with sqlite3.connect(stack.database_path) as db:
            assert db.execute("SELECT release FROM p0_apply_adapter_fixture").fetchone()[0] == "a" * 40
        assert len(target.outcomes) == 1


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
