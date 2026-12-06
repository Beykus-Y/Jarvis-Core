"""End-to-end tests for initial bootstrap over legacy c00413a (v4 -> v5),
SSH-free subsequent self-updates with owner password confirmation, automatic
rollback, and update.terminal webhook delivery."""

from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
import stat
import subprocess
import sys
import tarfile
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import httpx2
import pytest
from starlette.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from deploy.updater.auto_updater import (  # noqa: E402
    AutoUpdateError,
    AutoUpdaterHooks,
    apply_confirmed_request,
    effective_worker_slots,
    process_pending_requests,
    set_worker_slots_in_env_file,
    validate_request_record,
    validate_worker_slot_pair,
    verify_worker_slots_report,
)
from deploy.updater.bootstrap_install import (  # noqa: E402
    BootstrapError,
    BootstrapPaths,
    ensure_supplementary_group_in_unit,
    run_bootstrap,
    sha256_file,
)
from jarvis_core.app import create_application  # noqa: E402
from jarvis_core.auth import hash_password  # noqa: E402
from jarvis_core.config import Settings  # noqa: E402
from jarvis_core.db import AUTH_SCHEMA, SCHEMA  # noqa: E402
from jarvis_core.self_update import ReleaseCandidate, SelfUpdateManager, _render_confirm_page  # noqa: E402

COMMIT_NEW = "1" * 40
COMMIT_V2 = "2" * 40
TAG_V1 = "v0.2.1"
TAG_V2 = "v0.2.2"

# Exact v4 agent_tasks schema (before v5 added base_ref and base_sha).
AGENT_SCHEMA_V4 = """
CREATE TABLE IF NOT EXISTS agent_tasks (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL UNIQUE,
    request_hash TEXT NOT NULL,
    project TEXT NOT NULL,
    project_path TEXT NOT NULL,
    executor TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    reasoning TEXT,
    subscription TEXT,
    prompt TEXT NOT NULL,
    timeout_seconds INTEGER NOT NULL,
    branch TEXT,
    worktree TEXT,
    workdir TEXT,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    started_at TEXT,
    completed_at TEXT,
    updated_at TEXT NOT NULL
);
"""


def _create_legacy_v4_db(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(SCHEMA)
        conn.executescript(AUTH_SCHEMA)
        conn.executescript(AGENT_SCHEMA_V4)
        conn.execute(
            "INSERT INTO oauth_clients(client_id, client_json_encrypted, created_at) VALUES(?,?,?)",
            ("client-prod-1", b"encrypted-client-blob", "2026-12-01T00:00:00Z"),
        )
        conn.execute(
            "INSERT INTO oauth_access_tokens("
            "token_hash, grant_id, client_id, scopes_json, resource, subject, created_at, expires_at"
            ") VALUES(?,?,?,?,?,?,?,?)",
            (
                "a" * 64,
                "grant-prod-1",
                "client-prod-1",
                '["jarvis.read","jarvis.write"]',
                "https://jarvis.beykus.fun/mcp",
                "owner",
                "2026-12-01T00:00:00Z",
                4102444800.0,
            ),
        )
        conn.execute(
            "INSERT INTO subscriptions("
            "id, principal, name, arguments_json, callback_url, secret_encrypted, active, created_at, updated_at"
            ") VALUES(?,?,?,?,?,?,?,?,?)",
            (
                "sub-update-1",
                "local",
                "update.terminal",
                "{}",
                "https://jarvis.example/webhook",
                b"encrypted-webhook-secret",
                1,
                "2026-12-01T00:00:00Z",
                "2026-12-01T00:00:00Z",
            ),
        )
        conn.execute(
            "INSERT INTO tasks(id, kind, label, status, created_at, complete_at, event_emitted) VALUES(?,?,?,?,?,?,?)",
            ("task-hist-1", "test", "keep-me", "completed", "2026-12-01T00:00:00Z", "2026-12-01T00:01:00Z", 1),
        )
        conn.execute(
            "INSERT INTO agent_tasks("
            "id, run_id, request_hash, project, project_path, executor, provider, model, prompt, "
            "timeout_seconds, status, created_at, updated_at"
            ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "ag-hist-1",
                "run-1",
                "hash-1",
                "demo",
                "/var/lib/jarvis-worker/projects/demo",
                "opencode",
                "opencode",
                "opencode/free",
                "hello",
                60,
                "completed",
                "2026-12-01T00:00:00Z",
                "2026-12-01T00:01:00Z",
            ),
        )
        conn.execute("PRAGMA user_version=4")
        conn.commit()
    finally:
        conn.close()


def _build_tar_zst(dest: Path, prefix: str, files: dict[str, tuple[bytes, int]]) -> Path:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        root_info = tarfile.TarInfo(prefix)
        root_info.type = tarfile.DIRTYPE
        root_info.mode = 0o755
        tar.addfile(root_info)
        for rel_path, (content, mode) in files.items():
            info = tarfile.TarInfo(f"{prefix}/{rel_path}")
            info.type = tarfile.REGTYPE
            info.size = len(content)
            info.mode = mode
            tar.addfile(info, io.BytesIO(content))
    compressed = subprocess.run(
        ["zstd", "-q", "-c"],
        input=buf.getvalue(),
        capture_output=True,
        check=True,
    ).stdout
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(compressed)
    return dest


def _make_fake_app_bundle(dest: Path) -> Path:
    # A real executable wrapper pointing to the current Python interpreter + repo src
    # so init-db, init-maintenance, and provision-maintenance-token execute real code!
    cli_script = (
        f'#!/bin/sh\nset -eu\nexport PYTHONPATH={ROOT}/src\nexec {sys.executable} -m jarvis_core.cli "$@"\n'
    ).encode()
    return _build_tar_zst(
        dest,
        "release",
        {
            ".venv/bin/jarvis-core": (cli_script, 0o755),
            "runtime-target.json": (
                json.dumps(
                    {
                        "os": "Ubuntu 22.04",
                        "architecture": "x86_64",
                        "implementation": "CPython",
                        "python": "3.10",
                        "abi": "cp310",
                        "soabi": "cpython-310-x86_64-linux-gnu",
                        "system_python": "python3.10",
                    }
                ).encode("utf-8"),
                0o644,
            ),
        },
    )


def _make_fake_updater_bundle(dest: Path, commit: str) -> Path:
    return _build_tar_zst(
        dest,
        "updater",
        {
            "updater-runtime.json": (
                json.dumps({"schema_version": 1, "commit": commit, "updater_sources": {}}).encode("utf-8"),
                0o644,
            ),
            "runtime-target.json": (b"{}", 0o644),
        },
    )


def _make_bootstrap_paths(root: Path) -> BootstrapPaths:
    paths = BootstrapPaths(
        release_root=root / "opt/jarvis-core-releases",
        current_link=root / "opt/jarvis-core-current",
        updater_release_root=root / "opt/jarvis-core-updater/releases",
        updater_current_link=root / "opt/jarvis-core-updater/current",
        data_dir=root / "var/lib/jarvis-core",
        env_file=root / "etc/jarvis-core/jarvis.env",
        worker_env_file=root / "etc/jarvis-worker/worker.env",
        updater_config_dir=root / "etc/jarvis-core-updater",
        updater_state_root=root / "var/lib/jarvis-core-updater",
        backup_root=root / "var/backups/jarvis-core-updater",
        systemd_dir=root / "etc/systemd/system",
    )
    (root / "opt/jarvis-core-legacy").mkdir(parents=True)
    os.symlink(str(root / "opt/jarvis-core-legacy"), str(paths.current_link))
    paths.data_dir.mkdir(parents=True, exist_ok=True)
    paths.env_file.parent.mkdir(parents=True, exist_ok=True)
    pw_hash = hash_password("OwnerSecret123!")
    paths.env_file.write_text(
        "JARVIS_AUTH_MODE=oauth\n"
        "JARVIS_PUBLIC_BASE_URL=https://jarvis.beykus.fun\n"
        f"JARVIS_OAUTH_PASSWORD_HASH={pw_hash}\n"
        f"JARVIS_WORKER_ROOT={root / 'var/lib/jarvis-worker'}\n"
        "JARVIS_EXECUTOR_USER=jarvis-exec\n",
        encoding="utf-8",
    )
    paths.worker_env_file.parent.mkdir(parents=True, exist_ok=True)
    paths.worker_env_file.write_text(
        f"JARVIS_WORKER_ROOT={root / 'var/lib/jarvis-worker'}\nJARVIS_AGENT_MAX_CONCURRENCY=1\n",
        encoding="utf-8",
    )
    paths.secrets_key.write_bytes(b"super-secret-fernet-key-bytes")
    os.chmod(paths.secrets_key, 0o600)
    _create_legacy_v4_db(paths.database)
    return paths


def test_worker_slot_request_is_strict_and_legacy_request_remains_unchanged(tmp_path: Path):
    request = {
        "schema_version": 1,
        "repository": "Beykus-Y/Jarvis-Core",
        "update_id": "upd_test0001",
        "release_tag": "v0.2.6",
        "commit": COMMIT_NEW,
        "asset_name": f"jarvis-core-offline-{COMMIT_NEW}.tar.zst",
        "asset_sha256": "a" * 64,
        "expires_at": "2099-01-01T00:00:00Z",
    }
    assert "worker_slots" not in validate_request_record(request)
    for invalid in (True, False, 0, 4, "2", 2.0):
        with pytest.raises(AutoUpdateError, match="worker_slots"):
            validate_request_record({**request, "schema_version": 2, "worker_slots": invalid})
    for valid in (1, 2, 3):
        assert validate_request_record({**request, "schema_version": 2, "worker_slots": valid})["worker_slots"] == valid
    with pytest.raises(AutoUpdateError, match="schema_version"):
        validate_request_record({**request, "worker_slots": 2})

    env_file = tmp_path / "worker.env"
    original = b"# keep\nJARVIS_AGENT_MAX_CONCURRENCY=1\nCPU_LIMIT=2\n"
    env_file.write_bytes(original)
    returned = set_worker_slots_in_env_file(env_file, 3)
    assert returned == original
    assert env_file.read_bytes() == b"# keep\nJARVIS_AGENT_MAX_CONCURRENCY=3\nCPU_LIMIT=2\n"
    with pytest.raises(AutoUpdateError, match="integer"):
        set_worker_slots_in_env_file(env_file, True)

    verify_worker_slots_report(
        {"resource_limits": {"max_concurrency": 2}, "worker_runtime": {"status": "ready", "max_concurrency": 2}},
        2,
    )
    with pytest.raises(AutoUpdateError, match="worker_identity_unavailable_or_invalid"):
        verify_worker_slots_report(
            {
                "resource_limits": {"max_concurrency": 2},
                "worker_runtime": {
                    "status": "unknown",
                    "reason_code": "worker_identity_unavailable_or_invalid",
                },
            },
            2,
        )
    with pytest.raises(AutoUpdateError, match="worker_report_unavailable_or_invalid"):
        verify_worker_slots_report(
            {
                "resource_limits": {"max_concurrency": 2},
                "worker_runtime": {"status": "unknown", "reason_code": "untrusted-path-secret"},
            },
            2,
        )
    with pytest.raises(AutoUpdateError, match="worker_spool_not_traversable"):
        verify_worker_slots_report(
            {
                "resource_limits": {"max_concurrency": 2},
                "worker_runtime": {"status": "unknown", "reason_code": "worker_spool_not_traversable"},
            },
            2,
        )

    core_env = tmp_path / "control.env"
    worker_env = tmp_path / "isolated-worker.env"
    core_env.write_text("JARVIS_AGENT_MAX_CONCURRENCY=2\n", encoding="utf-8")
    worker_env.write_text("JARVIS_AGENT_MAX_CONCURRENCY=1\n", encoding="utf-8")
    before = (core_env.read_bytes(), worker_env.read_bytes())
    with pytest.raises(AutoUpdateError, match="disagree"):
        validate_worker_slot_pair(core_env, worker_env)
    assert (core_env.read_bytes(), worker_env.read_bytes()) == before
    worker_env.write_text("JARVIS_WORKER_ROOT=/tmp/worker\n", encoding="utf-8")
    assert effective_worker_slots(worker_env) == 1


def test_slot_pair_mismatch_fails_before_download_or_maintenance(tmp_path: Path):
    paths = _make_bootstrap_paths(tmp_path)
    core_before = paths.env_file.read_bytes()
    worker_before = paths.worker_env_file.read_bytes()
    paths.env_file.write_text(core_before.decode() + "JARVIS_AGENT_MAX_CONCURRENCY=2\n", encoding="utf-8")
    paths.worker_env_file.write_text("JARVIS_AGENT_MAX_CONCURRENCY=1\n", encoding="utf-8")
    before = (paths.env_file.read_bytes(), paths.worker_env_file.read_bytes())
    calls: list[str] = []
    request = {
        "schema_version": 2,
        "repository": "Beykus-Y/Jarvis-Core",
        "update_id": "upd_test0002",
        "release_tag": "v0.2.6",
        "commit": COMMIT_NEW,
        "asset_name": f"jarvis-core-offline-{COMMIT_NEW}.tar.zst",
        "asset_sha256": "a" * 64,
        "expires_at": "2099-01-01T00:00:00Z",
        "worker_slots": 3,
    }
    with pytest.raises(AutoUpdateError, match="disagree"):
        apply_confirmed_request(
            request,
            paths=paths,
            manage_systemd=False,
            core_user=None,
            hooks=AutoUpdaterHooks(
                download_asset=lambda *_args: calls.append("download"),
                begin_maintenance=lambda _token: calls.append("maintenance") or {},
            ),
        )
    assert calls == []
    assert (paths.env_file.read_bytes(), paths.worker_env_file.read_bytes()) == before
    assert paths.env_file.read_bytes() != core_before
    assert paths.worker_env_file.read_bytes() != worker_before


def test_bootstrap_migrates_v4_to_v5_preserves_state_and_fences_first_boot(tmp_path: Path, monkeypatch):
    paths = _make_bootstrap_paths(tmp_path)
    app_bundle = _make_fake_app_bundle(tmp_path / f"jarvis-core-offline-{COMMIT_NEW}.tar.zst")
    updater_bundle = _make_fake_updater_bundle(
        tmp_path / f"jarvis-core-updater-runtime-{COMMIT_NEW}.tar.zst", COMMIT_NEW
    )

    # Stub only the offline venv build inside updater install so unit test stays fast & offline.
    def _fake_updater_install(bundle: Path, dest: Path, **_kwargs) -> Path:
        dest.mkdir(parents=True, exist_ok=True)
        (dest / ".venv/bin").mkdir(parents=True, exist_ok=True)
        return dest

    monkeypatch.setattr("deploy.updater.bootstrap_install.install_updater_runtime_bundle", _fake_updater_install)

    observed: dict[str, object] = {}

    def _health(token: str | None, gen: int) -> dict[str, object]:
        # Verify maintenance.sqlite3 is ALREADY initialized in health_only before Core starts!
        conn = sqlite3.connect(paths.maintenance_db)
        try:
            row = conn.execute("SELECT mode, generation FROM maintenance_state WHERE singleton=1").fetchone()
        finally:
            conn.close()
        assert row == ("health_only", 1)
        assert token is not None and len(token) >= 20
        observed["gen"] = gen
        return {"ok": True}

    def _resume(token: str | None, gen: int) -> dict[str, object]:
        assert token is not None and gen == 1
        return {"mode": "normal", "generation": 1}

    result = run_bootstrap(
        app_bundle=app_bundle,
        updater_bundle=updater_bundle,
        commit=COMMIT_NEW,
        expected_app_sha256=sha256_file(app_bundle),
        expected_updater_sha256=sha256_file(updater_bundle),
        paths=paths,
        manage_systemd=False,
        core_user=None,
        health_hook=_health,
        resume_hook=_resume,
    )
    assert result["status"] == "succeeded"
    assert result["schema_version"] == 5
    assert os.readlink(paths.current_link) == str(paths.release_root / COMMIT_NEW)
    assert paths.maintenance_token_file.is_file()
    assert stat.S_IMODE(paths.maintenance_token_file.stat().st_mode) == 0o400

    # Verify all legacy OAuth, webhook, task, agent_task, key, and env state was preserved!
    assert paths.secrets_key.read_bytes() == b"super-secret-fernet-key-bytes"
    assert "JARVIS_PUBLIC_BASE_URL=https://jarvis.beykus.fun" in paths.env_file.read_text(encoding="utf-8")
    conn = sqlite3.connect(paths.database)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 5
        assert conn.execute("SELECT client_id FROM oauth_clients").fetchall() == [("client-prod-1",)]
        assert conn.execute("SELECT id, name FROM subscriptions").fetchall() == [("sub-update-1", "update.terminal")]
        assert conn.execute("SELECT id FROM tasks").fetchall() == [("task-hist-1",)]
        assert conn.execute("SELECT id, base_ref, base_sha FROM agent_tasks").fetchall() == [("ag-hist-1", None, None)]
        # Verify local-updater maintenance token was inserted without touching existing OAuth token!
        tokens = conn.execute("SELECT client_id, scopes_json FROM oauth_access_tokens ORDER BY client_id").fetchall()
        assert len(tokens) == 2
        assert tokens[0][0] == "client-prod-1"
        assert tokens[1][0] == "local-updater"
        assert "jarvis.maintenance" in tokens[1][1]
    finally:
        conn.close()


def test_bootstrap_rolls_back_symlink_db_and_key_on_health_failure(tmp_path: Path, monkeypatch):
    paths = _make_bootstrap_paths(tmp_path)
    app_bundle = _make_fake_app_bundle(tmp_path / f"jarvis-core-offline-{COMMIT_NEW}.tar.zst")
    updater_bundle = _make_fake_updater_bundle(
        tmp_path / f"jarvis-core-updater-runtime-{COMMIT_NEW}.tar.zst", COMMIT_NEW
    )

    monkeypatch.setattr(
        "deploy.updater.bootstrap_install.install_updater_runtime_bundle",
        lambda _b, dest, **_kw: (dest.mkdir(parents=True, exist_ok=True), dest)[1],
    )

    def _failing_health(_token: str | None, _gen: int) -> dict[str, object]:
        raise BootstrapError("simulated post-switch health check failure")

    with pytest.raises(BootstrapError, match="rolled back cleanly"):
        run_bootstrap(
            app_bundle=app_bundle,
            updater_bundle=updater_bundle,
            commit=COMMIT_NEW,
            paths=paths,
            manage_systemd=False,
            core_user=None,
            health_hook=_failing_health,
        )

    # Symlink restored to legacy release, DB restored to v4, maintenance sidecar removed!
    assert os.readlink(paths.current_link) == str(tmp_path / "opt/jarvis-core-legacy")
    assert not paths.maintenance_db.exists()
    conn = sqlite3.connect(paths.database)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 4
        assert conn.execute("SELECT client_id FROM oauth_clients").fetchall() == [("client-prod-1",)]
        assert conn.execute("SELECT id FROM subscriptions").fetchall() == [("sub-update-1",)]
    finally:
        conn.close()


def test_ensure_supplementary_group_in_unit_adds_jarvis_control(tmp_path: Path):
    unit = tmp_path / "jarvis-core.service"
    unit.write_text(
        "[Service]\nUser=jarvis-core\nGroup=jarvis-core\nSupplementaryGroups=jarvis-worker\n", encoding="utf-8"
    )
    assert ensure_supplementary_group_in_unit(unit) is True
    assert "SupplementaryGroups=jarvis-worker jarvis-control" in unit.read_text(encoding="utf-8")
    assert ensure_supplementary_group_in_unit(unit) is False


class _FakeReleaseSource:
    def __init__(self, candidate: ReleaseCandidate) -> None:
        self.candidate = candidate

    def resolve_release(self, target: str = "latest") -> ReleaseCandidate:
        return self.candidate


def test_ssh_free_self_update_owner_confirm_auto_apply_and_rollback(tmp_path: Path, monkeypatch):
    paths = _make_bootstrap_paths(tmp_path)
    # Create outbox dir owned by current user with strict non-group-writable parent chain.
    for parent in (tmp_path / "var", tmp_path / "var/lib", paths.updater_state_root):
        parent.mkdir(parents=True, exist_ok=True)
        os.chmod(parent, 0o755)
    paths.update_outbox_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(paths.update_outbox_dir, 0o700)

    bundle = _make_fake_app_bundle(tmp_path / f"jarvis-core-offline-{COMMIT_V2}.tar.zst")
    bundle_sha = sha256_file(bundle)
    sums_file = tmp_path / "SHA256SUMS"
    sums_file.write_text(f"{bundle_sha}  {bundle.name}\n", encoding="utf-8")

    pw_hash = hash_password("OwnerSecret123!")
    settings = Settings(
        data_dir=paths.data_dir,
        public_base_url="https://jarvis.beykus.fun",
        auth_mode="oauth",
        oauth_password_hash=pw_hash,
        worker_root=tmp_path / "var/lib/jarvis-worker",
        executor_user="jarvis-exec",
        agent_max_concurrency=1,
    )
    app_obj = create_application(settings)
    # A separate disposable MCP runtime models the service after the updater's
    # stop/start boundary while the updater fixture owns its own state DB.
    probe_data_dir = tmp_path / "mcp-runtime-state"
    probe_settings = replace(settings, data_dir=probe_data_dir, db_path=probe_data_dir / "jarvis.db")
    probe_app = create_application(probe_settings)
    probe_app.runtime.db.close()
    probe_app.runtime.db.open()
    worker_identity_path = settings.worker_root / "worker-identity.json"
    settings.worker_root.mkdir(parents=True, exist_ok=True)

    def _live_limits_after_restart(control_slots: int, worker_slots: int) -> dict[str, object]:
        probe_app.runtime.agents.settings = replace(
            probe_app.runtime.agents.settings, agent_max_concurrency=control_slots
        )
        worker_identity_path.write_text(
            json.dumps(
                {
                    "worker_epoch": "epoch_" + ("a" * 32),
                    "pid": os.getpid(),
                    "heartbeat_at": datetime.now(timezone.utc).isoformat(),
                    "max_concurrency": worker_slots,
                    "cpu_limit": 2,
                    "memory_limit_mb": 2048,
                }
            ),
            encoding="utf-8",
        )
        return probe_app.runtime.agents.limits()

    app_obj.runtime.self_update = SelfUpdateManager(
        settings,
        release_source=_FakeReleaseSource(
            ReleaseCandidate(
                tag=TAG_V2,
                commit=COMMIT_V2,
                asset_name=bundle.name,
                asset_sha256=bundle_sha,
                updater_asset_name=None,
                updater_asset_sha256=None,
                published_at="2026-12-05T16:00:00Z",
                html_url=f"https://github.com/Beykus-Y/Jarvis-Core/releases/tag/{TAG_V2}",
            )
        ),
    )
    monkeypatch.setattr(
        "jarvis_core.self_update.get_installed_identity",
        lambda: {"core": {"commit": "9" * 40, "version": "0.2.5"}},
    )
    release_source = app_obj.runtime.self_update.release_source
    app_obj.runtime.self_update.release_source = _FakeReleaseSource(
        ReleaseCandidate(
            tag=TAG_V2,
            commit="9" * 40,
            asset_name=f"jarvis-core-offline-{'9' * 40}.tar.zst",
            asset_sha256=bundle_sha,
            updater_asset_name=None,
            updater_asset_sha256=None,
            published_at="2026-12-05T16:00:00Z",
            html_url=f"https://github.com/Beykus-Y/Jarvis-Core/releases/tag/{TAG_V2}",
        )
    )
    with pytest.raises(ValueError, match="currently installed release"):
        app_obj.runtime.self_update.create_update_request("latest", worker_slots=2)
    app_obj.runtime.self_update.release_source = release_source
    # Re-register route pointing to test manager via TestClient on custom manager route
    from jarvis_core.self_update import register_update_confirm_route

    # Step 1: Jarvis requests update -> gets confirmation URL
    req = app_obj.runtime.self_update.create_update_request("latest", worker_slots=2)
    assert req["status"] == "pending_owner_confirmation"
    assert req["confirm_url"].startswith("https://jarvis.beykus.fun/oauth/update-confirm?")
    update_id = req["update_id"]
    token = req["confirm_url"].split("token=")[1]

    # Step 2: Wrong password is rejected and does NOT queue update
    with pytest.raises(ValueError, match="Invalid owner password"):
        app_obj.runtime.self_update.approve_pending(update_id, token, "WrongPassword")
    assert not (paths.update_requests_dir / f"{update_id}.json").exists()

    # Step 3: Owner confirms with valid password -> queued in update-requests/
    pending = app_obj.runtime.self_update.load_pending(update_id, token)
    assert (
        pending and "Worker slots</dt><dd>2" in _render_confirm_page(record=pending, confirm_token=token).body.decode()
    )
    approved = app_obj.runtime.self_update.approve_pending(update_id, token, "OwnerSecret123!")
    assert approved["update_id"] == update_id
    assert approved["worker_slots"] == 2
    assert (paths.update_requests_dir / f"{update_id}.json").is_file()

    # Step 4: Independent updater processes queued request -> applies & writes TerminalOutcome to outbox!
    def _fake_download(_tag: str, name: str, dst: Path) -> Path:
        src = sums_file if name == "SHA256SUMS" else bundle
        dst.write_bytes(src.read_bytes())
        return dst

    import deploy.updater.auto_updater as auto_updater_module

    original_set_slots = auto_updater_module.set_worker_slots_in_env_file
    expected_update_id = {"id": update_id}

    def _assert_backups_precede_mutation(path: Path, slots: int) -> bytes:
        backup_dir = paths.backup_root / expected_update_id["id"]
        assert (backup_dir / "jarvis.env").is_file()
        assert (backup_dir / "worker.env").is_file()
        if path == paths.env_file:
            assert (backup_dir / "jarvis.env").read_bytes() == paths.env_file.read_bytes()
            assert (backup_dir / "worker.env").read_bytes() == paths.worker_env_file.read_bytes()
            assert (backup_dir / "previous-release.txt").read_text(encoding="utf-8").strip() == os.readlink(
                paths.current_link
            )
        assert stat.S_IMODE((backup_dir / "jarvis.env").stat().st_mode) == 0o600
        assert stat.S_IMODE((backup_dir / "worker.env").stat().st_mode) == 0o600
        return original_set_slots(path, slots)

    monkeypatch.setattr(auto_updater_module, "set_worker_slots_in_env_file", _assert_backups_precede_mutation)

    outcomes = process_pending_requests(
        paths=paths,
        manage_systemd=False,
        core_user=None,
        hooks=AutoUpdaterHooks(
            download_asset=_fake_download,
            begin_maintenance=lambda _tok: {"mode": "health_only", "active": 0, "generation": 7},
            health_check=lambda _tok, _gen: {"ok": True},
            agent_limits_check=lambda _tok: _live_limits_after_restart(2, 2),
            resume_maintenance=lambda _tok, _gen: {"mode": "normal", "generation": 7},
        ),
    )
    assert len(outcomes) == 1
    assert outcomes[0]["status"] == "succeeded"
    assert outcomes[0]["rollback"] == "not_needed"
    assert os.readlink(paths.current_link) == str(paths.release_root / COMMIT_V2)
    assert "JARVIS_AGENT_MAX_CONCURRENCY=2" in paths.env_file.read_text(encoding="utf-8")
    assert "JARVIS_AGENT_MAX_CONCURRENCY=2" in paths.worker_env_file.read_text(encoding="utf-8")

    outbox_path = Path(outcomes[0]["outbox_file"])
    assert outbox_path.is_file()
    outbox_payload = json.loads(outbox_path.read_text(encoding="utf-8"))
    assert outbox_payload["update_id"] == update_id
    assert outbox_payload["commit"] == COMMIT_V2
    assert outbox_payload["status"] == "succeeded"

    # Step 5: Replay of same update_id is ignored!
    (paths.update_requests_dir / f"{update_id}.json").write_text(json.dumps(approved), encoding="utf-8")
    replayed = process_pending_requests(paths=paths, manage_systemd=False, core_user=None)
    assert replayed == []

    # Step 6: Health check failure triggers automatic rollback and writes rolled_back outcome!
    before_core_env = paths.env_file.read_bytes()
    before_worker_env = paths.worker_env_file.read_bytes()
    req2 = app_obj.runtime.self_update.create_update_request("latest", worker_slots=3)
    uid2 = req2["update_id"]
    expected_update_id["id"] = uid2
    tok2 = req2["confirm_url"].split("token=")[1]
    app_obj.runtime.self_update.approve_pending(uid2, tok2, "OwnerSecret123!")

    def _fail_health(_tok: str | None, _gen: int) -> dict[str, object]:
        raise RuntimeError("simulated broken release health check")

    outcomes2 = process_pending_requests(
        paths=paths,
        manage_systemd=False,
        core_user=None,
        hooks=AutoUpdaterHooks(
            download_asset=_fake_download,
            begin_maintenance=lambda _tok: {"mode": "health_only", "active": 0, "generation": 8},
            health_check=lambda _tok, _gen: {"ok": True},
            agent_limits_check=lambda _tok: _live_limits_after_restart(3, 2),
            resume_maintenance=lambda _tok, _gen: {"mode": "normal", "generation": 8},
        ),
    )
    assert len(outcomes2) == 1
    assert outcomes2[0]["status"] == "rolled_back"
    assert outcomes2[0]["rollback"] == "completed"
    assert paths.env_file.read_bytes() == before_core_env
    assert paths.worker_env_file.read_bytes() == before_worker_env
    assert probe_app.runtime.agents.limits()["worker_runtime"]["status"] == "mismatch"
    probe_app.runtime.db.close()
    # Verify register_update_confirm_route symbol is importable and callable
    assert callable(register_update_confirm_route)


def test_update_confirm_http_route_roundtrip(tmp_path: Path):
    pw_hash = hash_password("RouteSecret123!")
    settings = Settings(
        data_dir=tmp_path / "data",
        public_base_url="http://127.0.0.1:8765",
        auth_mode="none",
        oauth_password_hash=pw_hash,
    )
    app_obj = create_application(settings)
    app_obj.runtime.self_update.release_source = _FakeReleaseSource(
        ReleaseCandidate(
            tag=TAG_V1,
            commit=COMMIT_NEW,
            asset_name=f"jarvis-core-offline-{COMMIT_NEW}.tar.zst",
            asset_sha256=hashlib.sha256(b"dummy").hexdigest(),
            updater_asset_name=None,
            updater_asset_sha256=None,
            published_at="2026-12-05T16:00:00Z",
            html_url=f"https://github.com/Beykus-Y/Jarvis-Core/releases/tag/{TAG_V1}",
        )
    )
    req = app_obj.runtime.self_update.create_update_request("latest")
    update_id = req["update_id"]
    token = req["confirm_url"].split("token=")[1]

    with TestClient(app_obj.app) as client:
        # GET confirmation page
        get_resp = client.get(f"/oauth/update-confirm?id={update_id}&token={token}")
        assert get_resp.status_code == 200
        assert TAG_V1 in get_resp.text
        assert COMMIT_NEW in get_resp.text

        # POST wrong password -> 403
        bad_resp = client.post(
            "/oauth/update-confirm",
            data={"id": update_id, "token": token, "action": "approve", "password": "wrong"},
        )
        assert bad_resp.status_code == 403

        # POST right password -> 200 and queues request
        ok_resp = client.post(
            "/oauth/update-confirm",
            data={"id": update_id, "token": token, "action": "approve", "password": "RouteSecret123!"},
        )
        assert ok_resp.status_code == 200
        assert "approved" in ok_resp.text.lower()
        assert (settings.data_dir / "update-requests" / f"{update_id}.json").is_file()
        assert httpx2 is not None


def test_gh_cli_private_repo_lookup_and_download(tmp_path: Path):
    from deploy.updater.auto_updater import AutoUpdateError, download_release_asset
    from jarvis_core.self_update import GitHubReleaseSource, SelfUpdateError

    bundle_name = f"jarvis-core-offline-{COMMIT_NEW}.tar.zst"
    bundle_bytes = b"private-release-bundle-payload"
    bundle_sha = hashlib.sha256(bundle_bytes).hexdigest()

    token_file = tmp_path / "github-read-token"
    token_file.write_text("gho_fake_private_token_value\n", encoding="utf-8")
    os.chmod(token_file, 0o400)

    fake_gh = tmp_path / "fake-gh"
    fake_gh.write_text(
        f"""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

if os.environ.get("GH_TOKEN") != "gho_fake_private_token_value":
    sys.stderr.write("not logged into any GitHub hosts\\n")
    sys.exit(1)

args = sys.argv[1:]
if args[0] == "api":
    print(json.dumps({{
        "tag_name": "{TAG_V1}",
        "published_at": "2026-12-05T16:00:00Z",
        "html_url": "https://github.com/Beykus-Y/Jarvis-Core/releases/tag/{TAG_V1}",
        "assets": [
            {{"name": "{bundle_name}", "browser_download_url": "https://github.com/Beykus-Y/Jarvis-Core/releases/download/{TAG_V1}/{bundle_name}"}},
            {{"name": "SHA256SUMS", "browser_download_url": "https://github.com/Beykus-Y/Jarvis-Core/releases/download/{TAG_V1}/SHA256SUMS"}},
        ],
    }}))
    sys.exit(0)

if args[:2] == ["release", "download"]:
    dir_idx = args.index("--dir")
    pat_idx = args.index("--pattern")
    out_dir = Path(args[dir_idx + 1])
    pattern = args[pat_idx + 1]
    if pattern == "SHA256SUMS":
        (out_dir / "SHA256SUMS").write_text("{bundle_sha}  {bundle_name}\\n", encoding="utf-8")
    elif pattern == "{bundle_name}":
        (out_dir / "{bundle_name}").write_bytes({bundle_bytes!r})
    sys.exit(0)

sys.exit(2)
""",
        encoding="utf-8",
    )
    fake_gh.chmod(0o755)

    # 1. SelfUpdate GitHubReleaseSource resolves private release via gh api + gh release download
    source = GitHubReleaseSource(token_file=token_file, gh_bin=str(fake_gh))
    candidate = source.resolve_release("latest")
    assert candidate.tag == TAG_V1
    assert candidate.commit == COMMIT_NEW
    assert candidate.asset_sha256 == bundle_sha

    # 2. Missing auth produces a clear actionable instruction (and never leaks tokens)
    unauth_source = GitHubReleaseSource(token_file=tmp_path / "missing-token", gh_bin=str(fake_gh))
    with pytest.raises(SelfUpdateError, match="gh auth login"):
        unauth_source.resolve_release("latest")

    # 3. auto_updater download_release_asset downloads private asset via gh release download
    downloaded = download_release_asset(
        tag=TAG_V1,
        asset_name=bundle_name,
        dest_path=tmp_path / "out" / bundle_name,
        token_file=token_file,
        gh_bin=str(fake_gh),
    )
    assert downloaded.read_bytes() == bundle_bytes

    # 4. auto_updater unauthenticated produces clear error
    with pytest.raises(AutoUpdateError, match="gh auth login"):
        download_release_asset(
            tag=TAG_V1,
            asset_name=bundle_name,
            dest_path=tmp_path / "out2" / bundle_name,
            token_file=tmp_path / "missing-token",
            gh_bin=str(fake_gh),
        )


def test_bootstrap_provisions_github_token_with_0440_and_maintenance_0400(tmp_path: Path, monkeypatch):
    paths = _make_bootstrap_paths(tmp_path)
    app_bundle = _make_fake_app_bundle(tmp_path / f"jarvis-core-offline-{COMMIT_NEW}.tar.zst")
    updater_bundle = _make_fake_updater_bundle(
        tmp_path / f"jarvis-core-updater-runtime-{COMMIT_NEW}.tar.zst", COMMIT_NEW
    )
    token_src = tmp_path / "gh-token-src"
    token_src.write_text("gho_bootstrap_token_secret\n", encoding="utf-8")

    monkeypatch.setattr(
        "deploy.updater.bootstrap_install.install_updater_runtime_bundle",
        lambda _b, dest, **_kw: (dest.mkdir(parents=True, exist_ok=True), dest)[1],
    )

    result = run_bootstrap(
        app_bundle=app_bundle,
        updater_bundle=updater_bundle,
        commit=COMMIT_NEW,
        github_token_source=token_src,
        paths=paths,
        manage_systemd=False,
        core_user=None,
        health_hook=lambda _tok, _gen: {"ok": True},
        resume_hook=lambda _tok, _gen: {"mode": "normal", "generation": 1},
    )
    assert result["status"] == "succeeded"
    assert paths.github_token_file.read_text(encoding="utf-8").strip() == "gho_bootstrap_token_secret"
    assert stat.S_IMODE(paths.github_token_file.stat().st_mode) == 0o440
    assert stat.S_IMODE(paths.maintenance_token_file.stat().st_mode) == 0o400
    assert "gho_bootstrap_token_secret" not in json.dumps(result)


def test_real_mcp_2_3_health_check_begin_and_resume_maintenance(tmp_path: Path, server_factory):
    """Real MCP 2.3.0 server + OAuth + real wait_for_health_fenced + begin/resume_maintenance (no mocks)."""
    from deploy.updater.bootstrap_install import _mcp_call, wait_for_health_fenced
    from jarvis_core.cli import main as cli_main

    data_dir = tmp_path / "data"
    data_dir.mkdir(mode=0o700)
    pw_hash = hash_password("RealMcpSecret123!")

    # Initialize v5 DB and health_only maintenance gate BEFORE starting the real server.
    assert cli_main(["init-db", "--data-dir", str(data_dir)]) == 0
    assert cli_main(["init-maintenance", "--data-dir", str(data_dir), "--mode", "health_only"]) == 0

    settings = Settings(
        data_dir=data_dir,
        public_base_url="http://127.0.0.1:8765",
        auth_mode="oauth",
        oauth_password_hash=pw_hash,
    )
    server = server_factory(settings, public_url_from_bind=True)

    # Provision a real jarvis.maintenance token bound to the running server's public_mcp_url.
    env = os.environ.copy()
    env["JARVIS_PUBLIC_BASE_URL"] = server.base_url
    env["JARVIS_AUTH_MODE"] = "oauth"
    env["JARVIS_OAUTH_PASSWORD_HASH"] = pw_hash
    env["PYTHONPATH"] = str(ROOT / "src")
    proc = subprocess.run(
        [sys.executable, "-m", "jarvis_core.cli", "provision-maintenance-token", "--data-dir", str(data_dir)],
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    maint_token = proc.stdout.strip()
    assert len(maint_token) >= 20

    # 1. Real health check under initial health_only (generation=1) via official MCP 2.3.0 Client.
    health = wait_for_health_fenced(
        host="127.0.0.1",
        port=server.port,
        token=maint_token,
        expected_generation=1,
        oauth_enabled=True,
        timeout_seconds=15.0,
    )
    assert health["ping"]["status"] == "ok"
    assert health["maintenance"]["mode"] == "health_only"
    assert health["maintenance"]["generation"] == 1

    # 2. Real resume_maintenance(generation=1) -> normal.
    resumed = _mcp_call(
        host="127.0.0.1",
        port=server.port,
        token=maint_token,
        tool_name="resume_maintenance",
        arguments={"generation": 1},
    )
    assert resumed["mode"] == "normal"

    # 3. Real begin_maintenance() -> health_only (generation=2, active=0), as used by auto_updater.py.
    drained = _mcp_call(
        host="127.0.0.1",
        port=server.port,
        token=maint_token,
        tool_name="begin_maintenance",
        arguments={"timeout_seconds": 30.0},
    )
    assert drained["mode"] == "health_only"
    assert drained["active"] == 0
    gen2 = int(drained["generation"])
    assert gen2 > 1

    # 4. Verify --mcp-call-stdin helper path (used when system Python delegates to updater venv).
    stdin_payload = json.dumps(
        {
            "host": "127.0.0.1",
            "port": server.port,
            "token": maint_token,
            "tool_name": "get_maintenance_status",
            "arguments": {},
            "timeout": 15.0,
        }
    )
    helper_env = os.environ.copy()
    helper_env["PYTHONPATH"] = str(ROOT)
    helper_proc = subprocess.run(
        [sys.executable, "-m", "deploy.updater.bootstrap_install", "--mcp-call-stdin"],
        input=stdin_payload,
        env=helper_env,
        capture_output=True,
        text=True,
        check=True,
        timeout=20,
    )
    helper_status = json.loads(helper_proc.stdout)
    assert helper_status["mode"] == "health_only"
    assert helper_status["generation"] == gen2

    # 5. Real resume_maintenance(generation=gen2) -> normal again.
    resumed2 = _mcp_call(
        host="127.0.0.1",
        port=server.port,
        token=maint_token,
        tool_name="resume_maintenance",
        arguments={"generation": gen2},
    )
    assert resumed2["mode"] == "normal"


def test_bootstrap_reinstall_succeeds_after_rollback_with_existing_directories(tmp_path: Path, monkeypatch):
    """Re-running bootstrap for the same commit after a rolled-back attempt succeeds cleanly."""
    paths = _make_bootstrap_paths(tmp_path)
    app_bundle = _make_fake_app_bundle(tmp_path / f"jarvis-core-offline-{COMMIT_NEW}.tar.zst")
    updater_bundle = _make_fake_updater_bundle(
        tmp_path / f"jarvis-core-updater-runtime-{COMMIT_NEW}.tar.zst", COMMIT_NEW
    )

    def _fake_updater_install(_bundle: Path, dest: Path, **_kwargs) -> Path:
        if dest.exists():
            from deploy.updater.bootstrap_install import _rmtree_force

            _rmtree_force(dest)
        dest.mkdir(parents=True, exist_ok=True)
        (dest / ".venv/bin").mkdir(parents=True, exist_ok=True)
        readonly_file = dest / "readonly.marker"
        readonly_file.write_text("from-previous-attempt\n", encoding="utf-8")
        os.chmod(readonly_file, 0o444)
        return dest

    monkeypatch.setattr("deploy.updater.bootstrap_install.install_updater_runtime_bundle", _fake_updater_install)

    # Attempt 1: fails health check and rolls back, leaving release/updater/backup/config directories behind.
    with pytest.raises(BootstrapError, match="rolled back cleanly"):
        run_bootstrap(
            app_bundle=app_bundle,
            updater_bundle=updater_bundle,
            commit=COMMIT_NEW,
            paths=paths,
            manage_systemd=False,
            core_user=None,
            health_hook=lambda _tok, _gen: (_ for _ in ()).throw(BootstrapError("first attempt failed")),
        )

    assert (paths.release_root / COMMIT_NEW).is_dir()
    assert (paths.updater_release_root / COMMIT_NEW).is_dir()
    assert os.readlink(paths.current_link) == str(tmp_path / "opt/jarvis-core-legacy")

    # Mark a file inside the leftover app release read-only too.
    ro_app_file = paths.release_root / COMMIT_NEW / "leftover.ro"
    ro_app_file.write_text("leftover", encoding="utf-8")
    os.chmod(ro_app_file, 0o444)

    # Attempt 2: re-installing the same commit over existing directories succeeds cleanly!
    result = run_bootstrap(
        app_bundle=app_bundle,
        updater_bundle=updater_bundle,
        commit=COMMIT_NEW,
        paths=paths,
        manage_systemd=False,
        core_user=None,
        health_hook=lambda _tok, _gen: {"ok": True},
        resume_hook=lambda _tok, _gen: {"mode": "normal", "generation": 1},
    )
    assert result["status"] == "succeeded"
    assert result["schema_version"] == 5
    assert os.readlink(paths.current_link) == str(paths.release_root / COMMIT_NEW)
    assert not ro_app_file.exists()
