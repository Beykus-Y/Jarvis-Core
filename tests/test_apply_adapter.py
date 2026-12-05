from __future__ import annotations

import os
import sqlite3
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy.updater import apply_adapter as apply  # noqa: E402


class NeverVerifier:
    def verify(self, stage_id: str):
        raise AssertionError(f"verification should not run for {stage_id}")


class NeverLedger:
    def consume(self, *args, **kwargs):
        raise AssertionError("replay ledger should not be touched")


class FixtureRelease:
    approval_id = "update_12345678"
    commit = "b" * 40


class FixtureVerifier:
    def verify(self, stage_id: str):
        assert stage_id == "stage-1"
        return FixtureRelease()


class FixtureLedger:
    def __init__(self):
        self.consumed = []

    def consume(self, approval_id, *, consumed_at):
        self.consumed.append((approval_id, consumed_at))


class FixtureTarget:
    def __init__(self, *, fail_candidate_health=False, lose_fence=False, fail_install=False):
        self.initial = apply.MaintenanceState("normal", 1, 0, True, True, "observed")
        self.fenced = apply.MaintenanceState("health_only", 2, 0, True, False, "observed")
        self.fail_candidate_health = fail_candidate_health
        self.lose_fence = lose_fence
        self.fail_install = fail_install
        self.current = "a" * 40
        self.calls = []
        self.outcomes = []
        self._status_reads = 0

    @contextmanager
    def apply_lock(self):
        self.calls.append("lock")
        yield

    def preflight(self):
        self.calls.append("preflight")

    def initial_release(self):
        return self.current

    def status(self):
        self._status_reads += 1
        if self.lose_fence and self._status_reads >= 2:
            return apply.MaintenanceState("normal", 3, 0, True, True, "observed")
        if self._status_reads == 1:
            return self.initial
        return self.fenced

    def begin_drain(self, timeout_seconds):
        assert timeout_seconds > 0
        return self.fenced

    def stop_services(self):
        self.calls.append("stop")

    def backup(self, update_id):
        self.calls.append("backup")
        return Path("/fixture/backup")

    def install(self, release):
        self.calls.append("install")
        if self.fail_install:
            raise OSError("fixture install failure")
        return Path("/fixture/candidate")

    def switch(self, commit):
        self.calls.append(f"switch:{commit}")
        self.current = commit

    def start_services(self):
        self.calls.append("start")

    def health(self, generation):
        assert generation == 2
        self.calls.append("health")
        api = not self.fail_candidate_health or self.current == "a" * 40
        return apply.ApplyHealth(True, api, True, True, True, True)

    def restore(self, previous_commit, backup):
        self.calls.append("restore")
        assert backup == Path("/fixture/backup")
        self.current = previous_commit

    def resume(self, generation):
        self.calls.append("resume")
        assert generation == 2
        return apply.MaintenanceState("normal", 3, 0, True, True, "observed")

    def record_progress(self, release, phase, generation, backup_id):
        self.calls.append(f"progress:{phase}")

    def record_outcome(self, outcome):
        self.outcomes.append(outcome)


class StopAwareRollbackTarget(FixtureTarget):
    def __init__(self, *, stop_fail_on=None):
        super().__init__(fail_candidate_health=True)
        self.stop_fail_on = stop_fail_on
        self.stop_calls = 0
        self.stopped = False

    def status(self):
        self._status_reads += 1
        if self.stopped:
            self.calls.append("status_after_stop")
            raise apply.UpdateVerificationError("MCP status is unavailable after service stop")
        self.calls.append("status")
        return self.initial if self._status_reads == 1 else self.fenced

    def stop_services(self):
        self.calls.append("stop")
        self.stop_calls += 1
        if self.stop_calls == self.stop_fail_on:
            raise apply.UpdateVerificationError("writer service stop did not complete")
        self.stopped = True

    def restore(self, previous_commit, backup):
        assert self.stopped, "database restore requires all writer services to be stopped"
        super().restore(previous_commit, backup)

    def start_services(self):
        self.calls.append("start")
        self.stopped = False


def test_apply_is_disabled_before_verification_by_default(tmp_path):
    adapter = apply.ApplyAdapter(NeverVerifier(), NeverLedger(), object())
    with pytest.raises(apply.UpdateApplyDisabled, match="disabled"):
        adapter.apply("release-1")


def test_fixture_transaction_succeeds_only_after_health_and_resume():
    target = FixtureTarget()
    ledger = FixtureLedger()
    adapter = apply.ApplyAdapter(
        FixtureVerifier(),
        ledger,
        target,
        enabled=True,
        disposable_target_confirmed=True,
    )
    result = adapter.apply("stage-1")
    assert result.status == "succeeded"
    assert target.current == FixtureRelease.commit
    assert target.calls.index("health") < target.calls.index("resume")
    assert target.calls.index("resume") > target.calls.index("progress:resume_requested")
    assert len(target.outcomes) == 1
    assert ledger.consumed[0][0] == FixtureRelease.approval_id


def test_explicit_owner_authorization_uses_same_transaction_and_fence():
    target = FixtureTarget()
    adapter = apply.ApplyAdapter(
        FixtureVerifier(),
        FixtureLedger(),
        target,
        enabled=True,
        operator_authorized=True,
    )

    result = adapter.apply("stage-1")

    assert result.status == "succeeded"
    assert target.calls.index("health") < target.calls.index("resume")


def test_known_health_failure_rolls_back_only_while_fence_is_closed():
    target = FixtureTarget(fail_candidate_health=True)
    adapter = apply.ApplyAdapter(
        FixtureVerifier(),
        FixtureLedger(),
        target,
        enabled=True,
        disposable_target_confirmed=True,
    )
    result = adapter.apply("stage-1")
    assert result.status == "rolled_back"
    assert target.current == "a" * 40
    assert target.calls.count("restore") == 1
    assert target.calls.count("resume") == 1
    assert target.calls.index("restore") < target.calls.index("resume")


def test_rollback_uses_fresh_fence_before_stop_and_does_not_rpc_after_mcp_stops():
    target = StopAwareRollbackTarget()
    adapter = apply.ApplyAdapter(
        FixtureVerifier(),
        FixtureLedger(),
        target,
        enabled=True,
        disposable_target_confirmed=True,
    )

    result = adapter.apply("stage-1")

    assert result.status == "rolled_back"
    assert target._status_reads == 3  # final status check occurs only after restored services restart
    assert "status_after_stop" not in target.calls
    rollback_stop = len(target.calls) - 1 - target.calls[::-1].index("stop")
    restore = target.calls.index("restore")
    restart = len(target.calls) - 1 - target.calls[::-1].index("start")
    assert rollback_stop < restore < restart
    assert "status" not in target.calls[rollback_stop + 1 : restore]
    assert target.calls.index("restore") < target.calls.index("resume")


def test_rollback_never_restores_if_writer_stop_does_not_complete():
    target = StopAwareRollbackTarget(stop_fail_on=2)
    adapter = apply.ApplyAdapter(
        FixtureVerifier(),
        FixtureLedger(),
        target,
        enabled=True,
        disposable_target_confirmed=True,
    )

    result = adapter.apply("stage-1")

    assert result.status == "manual_recovery"
    assert "restore" not in target.calls
    assert "resume" not in target.calls


def test_fixed_systemd_stop_waits_until_main_process_is_gone(monkeypatch):
    control = apply.FixedSystemdControl()
    first_unit = apply.STOP_ORDER[0]
    calls = []
    states = iter(("deactivating\n312\n", "inactive\n0\n"))

    def fake_systemctl(*args, check=True):
        calls.append(args)
        if args[0] == "stop":
            return ""
        if args[0] == "show" and args[1] == first_unit:
            return next(states)
        if args[0] == "show":
            return "inactive\n0\n"
        raise AssertionError(f"unexpected systemctl operation {args[0]}")

    monkeypatch.setattr(control, "_systemctl", fake_systemctl)
    monkeypatch.setattr(apply, "STOP_POLL_SECONDS", 0)

    control.stop_all()

    first_stop = calls.index(("stop", first_unit))
    first_states = [index for index, call in enumerate(calls) if call[:2] == ("show", first_unit)]
    second_stop = calls.index(("stop", apply.STOP_ORDER[1]))
    assert len(first_states) == 2
    assert first_stop < first_states[0] < first_states[1] < second_stop


def test_fixed_systemd_stop_times_out_while_main_process_is_alive(monkeypatch):
    control = apply.FixedSystemdControl()
    calls = []

    def fake_systemctl(*args, check=True):
        calls.append(args)
        if args[0] == "stop":
            return ""
        return "deactivating\n312\n"

    monkeypatch.setattr(control, "_systemctl", fake_systemctl)
    monkeypatch.setattr(apply, "STOP_WAIT_SECONDS", 0.03)
    monkeypatch.setattr(apply, "STOP_POLL_SECONDS", 0.01)

    with pytest.raises(apply.UpdateVerificationError, match="fully stop before timeout"):
        control.stop_all()

    assert calls[0] == ("stop", apply.STOP_ORDER[0])
    assert all(call[:2] != ("stop", apply.STOP_ORDER[1]) for call in calls)


@pytest.mark.parametrize(
    ("unit", "path"),
    [
        ("jarvis-core.service", "deploy/systemd/jarvis-core.service.example"),
        ("jarvis-core-supervisor.service", "deploy/systemd/jarvis-core-supervisor.service.example"),
        ("jarvis-core-worker.service", "deploy/systemd/jarvis-core-worker.service.example"),
    ],
)
def test_fixed_service_examples_execute_the_installed_release(unit, path):
    text = (Path(__file__).resolve().parents[1] / path).read_text(encoding="utf-8")
    assert apply.validate_fixed_unit_text(unit, text)
    assert not apply.validate_fixed_unit_text(unit, text + "\nExecStartPre=/bin/true\n")


def test_lost_fence_evidence_forbids_database_rollback():
    target = FixtureTarget(fail_candidate_health=True, lose_fence=True)
    adapter = apply.ApplyAdapter(
        FixtureVerifier(),
        FixtureLedger(),
        target,
        enabled=True,
        disposable_target_confirmed=True,
    )
    result = adapter.apply("stage-1")
    assert result.status == "manual_recovery"
    assert "restore" not in target.calls
    assert "resume" not in target.calls


def test_pre_switch_failure_restarts_prior_release_under_fence():
    target = FixtureTarget(fail_install=True)
    adapter = apply.ApplyAdapter(
        FixtureVerifier(),
        FixtureLedger(),
        target,
        enabled=True,
        disposable_target_confirmed=True,
    )
    result = adapter.apply("stage-1")
    assert result.status == "manual_recovery"
    assert target.current == "a" * 40
    assert "start" in target.calls
    assert "restore" not in target.calls
    assert target.calls.count("resume") == 1


def test_unavailable_systemd_fails_closed_before_mutation(monkeypatch):
    monkeypatch.setattr(apply.os, "geteuid", lambda: 1000)
    with pytest.raises(apply.UpdateApplyDisabled, match="root"):
        apply.FixedSystemdControl().preflight()


def test_held_fence_requires_known_zero_active_and_same_generation():
    safe = apply.MaintenanceState("health_only", 8, 0, True, False, "observed")
    assert apply.ApplyAdapter._matches_held_fence(safe, 8)
    assert not apply.ApplyAdapter._matches_held_fence(safe, 7)
    assert not apply.ApplyAdapter._matches_held_fence(
        apply.MaintenanceState("health_only", 8, 1, True, False, "observed"), 8
    )
    assert not apply.ApplyAdapter._matches_held_fence(
        apply.MaintenanceState("health_only", 8, 0, False, False, "observed"), 8
    )
    assert not apply.ApplyAdapter._matches_held_fence(
        apply.MaintenanceState("health_only", 8, 0, True, True, "observed"), 8
    )


def test_fixed_backup_restores_sqlite_key_and_config_on_temp_target(tmp_path):
    root = tmp_path / "target"
    paths = apply.TargetPaths(
        release_root=root / "releases",
        current_link=root / "current",
        database=root / "state/jarvis.db",
        encryption_key=root / "state/secrets.key",
        service_config=root / "config/jarvis.env",
        backup_root=root / "backups",
        journal_root=root / "journal",
        terminal_outbox=root / "outbox",
        disposable_root=root / "disposable",
    )
    for directory in (
        paths.release_root,
        paths.database.parent,
        paths.service_config.parent,
        paths.backup_root,
        paths.journal_root,
        paths.terminal_outbox,
        paths.disposable_root,
    ):
        directory.mkdir(parents=True, mode=0o700)
    previous = "a" * 40
    (paths.release_root / previous).mkdir()
    paths.current_link.symlink_to(f"{paths.release_root.name}/{previous}")
    with sqlite3.connect(paths.database) as db:
        db.execute("CREATE TABLE sample (value TEXT)")
        db.execute("INSERT INTO sample VALUES ('before')")
    paths.database.chmod(0o600)
    paths.encryption_key.write_bytes(b"key-before")
    paths.encryption_key.chmod(0o600)
    paths.service_config.write_bytes(b"config-before\n")
    paths.service_config.chmod(0o600)

    filesystem = apply.FixedTargetFilesystem(paths, owner_uid=os.getuid())
    backup = filesystem.backup("update_12345678")
    with sqlite3.connect(paths.database) as db:
        db.execute("UPDATE sample SET value='after'")
    paths.encryption_key.write_bytes(b"key-after")
    paths.service_config.write_bytes(b"config-after\n")

    filesystem.restore(backup)
    with sqlite3.connect(paths.database) as db:
        assert db.execute("SELECT value FROM sample").fetchone()[0] == "before"
    assert paths.encryption_key.read_bytes() == b"key-before"
    assert paths.service_config.read_bytes() == b"config-before\n"
    assert filesystem.current_commit() == previous


def test_fixed_local_maintenance_pins_scopes_and_refuses_unapproved_tool():
    class Tokens:
        scopes = None

        def get_access_token(self, *, scopes):
            self.scopes = scopes
            return "temporary-token"

    token_source = Tokens()
    client = apply.FixedLocalMaintenanceControl(token_source)
    with pytest.raises(apply.UpdateVerificationError, match="unapproved"):
        client._call("start_arbitrary_service")
    assert token_source.scopes is None
    assert client.timeout_seconds == 10


def test_owner_token_file_is_scoped_root_owned_fixture_only(tmp_path):
    token_path = tmp_path / "maintenance-token"
    token_path.write_text("fixture-only-token\n", encoding="ascii")
    token_path.chmod(0o400)
    source = apply.FileMaintenanceTokenSource(token_path, owner_uid=os.getuid())

    assert source.get_access_token(scopes=("jarvis.read", "jarvis.maintenance")) == "fixture-only-token"
    with pytest.raises(apply.UpdateVerificationError, match="unapproved scope"):
        source.get_access_token(scopes=("jarvis.read", "jarvis.write"))

    token_path.chmod(0o600)
    with pytest.raises(apply.UpdateVerificationError, match="read-only"):
        source.get_access_token(scopes=("jarvis.read", "jarvis.maintenance"))


def test_fixed_target_apply_lock_rejects_a_second_process_on_temp_root(tmp_path, monkeypatch):
    journal = tmp_path / "journal"
    journal.mkdir(mode=0o700)
    target = object.__new__(apply.FixedSystemApplyTarget)
    target.paths = apply.TargetPaths(
        release_root=tmp_path / "releases",
        current_link=tmp_path / "current",
        database=tmp_path / "db",
        encryption_key=tmp_path / "key",
        service_config=tmp_path / "config",
        backup_root=tmp_path / "backup",
        journal_root=journal,
        terminal_outbox=tmp_path / "outbox",
        disposable_root=tmp_path / "disposable",
    )
    target.owner_uid = os.getuid()
    monkeypatch.setattr(apply, "_check_fixed_directory_chain", lambda path, *, owner_uid: None)
    with (
        target.apply_lock(),
        pytest.raises(apply.UpdateVerificationError, match="another apply"),
        target.apply_lock(),
    ):
        pytest.fail("nested apply lock unexpectedly succeeded")


def test_apply_timestamp_requires_timezone():
    with pytest.raises(apply.UpdateVerificationError, match="timezone-aware"):
        apply.ApplyAdapter._timestamp(datetime.now())
    assert apply.ApplyAdapter._timestamp(datetime.now(timezone.utc)).endswith("Z")


def test_manual_recovery_can_report_database_rollback_completed():
    outcome = apply.TerminalOutcome.from_mapping(
        {
            "schema_version": 1,
            "update_id": "update_12345678",
            "commit": "b" * 40,
            "status": "manual_recovery",
            "timestamps": {
                "started_at": "2026-01-01T00:00:00.000000Z",
                "completed_at": "2026-01-01T00:01:00.000000Z",
            },
            "health": {name: False for name in ("database", "api", "mcp", "supervisor", "worker")},
            "rollback": "completed",
        }
    )
    assert outcome.rollback == "completed"
