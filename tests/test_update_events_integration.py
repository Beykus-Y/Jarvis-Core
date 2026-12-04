from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import httpx2
import pytest
from conftest import TEST_SECRET, read_json, rpc, subscribe_event, wait_for

from jarvis_core.events import UPDATE_TERMINAL
from jarvis_core.update_events import (
    UPDATE_EVENT_NAME,
    UpdateOutcomeError,
    read_update_outbox,
    stable_update_event_id,
    validate_update_outcome,
)


def outcome_record(update_id: str = "updatecase001") -> dict:
    return {
        "schema_version": 1,
        "update_id": update_id,
        "commit": "a" * 40,
        "status": "succeeded",
        "timestamps": {
            "started_at": "2026-12-04T12:00:00.000000Z",
            "completed_at": "2026-12-04T12:01:00.000000Z",
        },
        "health": {"database": True, "api": True, "mcp": True, "supervisor": True, "worker": True},
        "rollback": "not_needed",
    }


def write_fixture_outcome(outbox: Path, record: dict) -> None:
    outbox.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = outbox / f"{record['update_id']}.json"
    path.write_text(json.dumps(record, sort_keys=True, separators=(",", ":")), encoding="utf-8")
    path.chmod(0o400)


def enable_staging_fixture_reader(monkeypatch) -> None:
    """Permit this user-owned temp fixture; policy itself has synthetic tests."""
    import jarvis_core.update_events as update_events_module

    monkeypatch.setattr(update_events_module, "_parent_directory_trusted", lambda _info: True)
    monkeypatch.setattr(update_events_module, "_directory_accessible_by_runtime", lambda _info: True)
    monkeypatch.setattr(update_events_module, "_file_accessible_by_runtime", lambda _info: True)


def sqlite_backup(source_path, backup_path) -> None:
    with sqlite3.connect(source_path) as source, sqlite3.connect(backup_path) as target:
        source.backup(target)


def sqlite_restore(backup_path, target_path) -> None:
    with sqlite3.connect(backup_path) as source, sqlite3.connect(target_path) as target:
        source.backup(target)


async def run_on_runtime_loop(runtime, awaitable):
    worker = runtime.events._worker
    loop = worker.get_loop() if worker is not None else runtime.events._wake._loop
    if loop is None:
        awaitable.close()
        raise AssertionError("runtime event loop is unavailable")
    future = asyncio.run_coroutine_threadsafe(awaitable, loop)
    return await asyncio.wrap_future(future)


@pytest.mark.asyncio
async def test_update_terminal_native_catalog_delivery_and_rollback_dedupe(
    settings, server_factory, callback_receiver, tmp_path, monkeypatch
):
    import jarvis_core.update_events as update_events_module

    fixture_outbox = settings.data_dir / "update-outbox"
    monkeypatch.setattr(update_events_module, "UPDATE_OUTBOX_ROOT", fixture_outbox)
    enable_staging_fixture_reader(monkeypatch)
    server = server_factory(settings)
    runtime = server.application.runtime
    definition = next(item for item in runtime.events.catalog() if item["name"] == UPDATE_EVENT_NAME)
    assert definition["delivery"] == ["webhook"]
    assert set(definition["payloadSchema"]["properties"]) == {
        "update_id",
        "commit",
        "status",
        "timestamps",
        "health",
        "rollback",
    }

    async with httpx2.AsyncClient() as http:
        listed = await rpc(
            http,
            server.url,
            "events/list",
            {
                "_meta": {
                    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                    "io.modelcontextprotocol/clientCapabilities": {},
                }
            },
        )
        assert listed.status_code == 200
        listed_names = {item["name"] for item in read_json(listed)["result"]["events"]}
        assert UPDATE_EVENT_NAME in listed_names
        subscribed = await subscribe_event(
            http,
            server.url,
            callback_receiver.url,
            name=UPDATE_EVENT_NAME,
            arguments={"update_id": "updatecase001"},
            secret=TEST_SECRET,
        )
        assert subscribed.status_code == 200, subscribed.text

    snapshot = tmp_path / "pre-import.sqlite"
    sqlite_backup(runtime.db.path, snapshot)
    record = outcome_record()
    write_fixture_outcome(fixture_outbox, record)

    assert await run_on_runtime_loop(runtime, runtime.import_update_outbox()) == 1
    delivered = await wait_for(lambda: callback_receiver.events or None)
    assert len(delivered) == 1
    event = delivered[0]["payload"]
    expected_event_id = stable_update_event_id(record["update_id"])
    assert delivered[0]["signature_valid"] is True
    assert event["name"] == UPDATE_EVENT_NAME
    assert event["eventId"] == expected_event_id == delivered[0]["headers"]["webhook-id"]
    assert set(event["data"]) == {"update_id", "commit", "status", "timestamps", "health", "rollback"}
    assert event["data"]["status"] == "succeeded"
    assert "path" not in event["data"] and "logs" not in event["data"]
    assert await run_on_runtime_loop(runtime, runtime.import_update_outbox()) == 0

    # Restore a DB snapshot from before import. The service-owned delivery journal
    # is outside that snapshot and prevents a second webhook after runtime restart.
    server.stop()
    sqlite_restore(snapshot, runtime.db.path)
    server = server_factory(settings)
    restarted = server.application.runtime
    await asyncio.sleep(0.15)
    assert callback_receiver.events and len(callback_receiver.events) == 1
    assert restarted.db.fetchone("SELECT 1 FROM event_occurrences WHERE event_id=?", (expected_event_id,)) is None
    assert restarted.events.update_delivery_ledger.was_delivered(expected_event_id)


@pytest.mark.asyncio
async def test_update_outbox_waits_for_normal_mode_and_imports_after_resume(
    settings, server_factory, callback_receiver, monkeypatch
):
    import jarvis_core.runtime as runtime_module
    import jarvis_core.update_events as update_events_module

    fixture_outbox = settings.data_dir / "update-outbox"
    monkeypatch.setattr(update_events_module, "UPDATE_OUTBOX_ROOT", fixture_outbox)
    enable_staging_fixture_reader(monkeypatch)
    server = server_factory(settings)
    runtime = server.application.runtime
    async with httpx2.AsyncClient() as http:
        subscribed = await subscribe_event(
            http,
            server.url,
            callback_receiver.url,
            name=UPDATE_EVENT_NAME,
            arguments={},
            secret=TEST_SECRET,
        )
        assert subscribed.status_code == 200

    status = await run_on_runtime_loop(runtime, runtime.begin_maintenance(timeout_seconds=5))
    assert status["mode"] == "health_only" and status["active"] == 0
    record = outcome_record("updatefenced001")
    write_fixture_outcome(fixture_outbox, record)

    def forbidden_read(_data_dir):
        raise AssertionError("outbox was read while health-only")

    original_reader = runtime_module.read_update_outbox
    runtime_module.read_update_outbox = forbidden_read
    try:
        assert await run_on_runtime_loop(runtime, runtime.import_update_outbox()) == 0
    finally:
        runtime_module.read_update_outbox = original_reader
    assert (
        runtime.db.fetchone(
            "SELECT 1 FROM event_occurrences WHERE event_id=?", (stable_update_event_id(record["update_id"]),)
        )
        is None
    )
    assert not runtime.events.update_delivery_ledger.path.exists()
    await asyncio.sleep(0.1)
    assert callback_receiver.events == []

    resumed = await run_on_runtime_loop(runtime, runtime.resume_maintenance(status["generation"]))
    assert resumed["mode"] == "normal"
    delivered = await wait_for(lambda: callback_receiver.events or None)
    assert len(delivered) == 1
    assert delivered[0]["payload"]["name"] == UPDATE_EVENT_NAME
    assert delivered[0]["payload"]["eventId"] == stable_update_event_id(record["update_id"])


def test_update_event_input_and_payload_are_strictly_allowlisted():
    assert UPDATE_TERMINAL.input_schema["additionalProperties"] is False
    assert UPDATE_TERMINAL.payload_schema["additionalProperties"] is False
    bad = outcome_record()
    bad["path"] = "/tmp/secret"
    with pytest.raises(UpdateOutcomeError):
        validate_update_outcome(bad)
    recoverable = outcome_record("manualcase001")
    recoverable.update(status="manual_recovery", rollback="completed")
    assert validate_update_outcome(recoverable)["rollback"] == "completed"


def test_root_group_fixture_contract_and_symlink_outbox_fail_closed(settings, tmp_path, monkeypatch):
    record = outcome_record()
    fixture_outbox = settings.data_dir / "update-outbox"
    write_fixture_outcome(fixture_outbox, record)
    import jarvis_core.update_events as update_events_module

    monkeypatch.setattr(update_events_module, "UPDATE_OUTBOX_ROOT", fixture_outbox)
    enable_staging_fixture_reader(monkeypatch)
    assert read_update_outbox()[0]["update_id"] == record["update_id"]

    alternate = tmp_path / "alternate"
    alternate.mkdir()
    (alternate / "update-case002.json").write_text("{}", encoding="utf-8")
    symlink_parent = tmp_path / "symlink-parent"
    symlink_parent.mkdir()
    symlink_outbox = symlink_parent / "update-outbox"
    symlink_outbox.symlink_to(alternate, target_is_directory=True)
    monkeypatch.setattr(update_events_module, "UPDATE_OUTBOX_ROOT", symlink_outbox)
    with pytest.raises(UpdateOutcomeError):
        read_update_outbox()


def test_root_control_group_metadata_allows_jarvis_and_denies_worker_and_bad_modes():
    import stat

    import jarvis_core.update_events as update_events_module

    directory = SimpleNamespace(st_mode=stat.S_IFDIR | 0o750, st_uid=0, st_gid=4200)
    record = SimpleNamespace(st_mode=stat.S_IFREG | 0o440, st_uid=0, st_gid=4200, st_nlink=1)
    assert update_events_module._directory_accessible_by_runtime(directory, euid=1200, groups={4200})
    assert update_events_module._file_accessible_by_runtime(record, euid=1200, groups={4200})

    # The isolated worker UID is not in the control reader group.
    assert not update_events_module._directory_accessible_by_runtime(directory, euid=1201, groups={4300})
    assert not update_events_module._file_accessible_by_runtime(record, euid=1201, groups={4300})
    # Root ownership does not bypass the dedicated service reader boundary.
    assert not update_events_module._directory_accessible_by_runtime(directory, euid=0, groups={4200})
    assert not update_events_module._file_accessible_by_runtime(record, euid=0, groups={4200})

    for mode in (0o770, 0o751, 0o755):
        unsafe_dir = SimpleNamespace(st_mode=stat.S_IFDIR | mode, st_uid=0, st_gid=4200)
        assert not update_events_module._directory_accessible_by_runtime(unsafe_dir, euid=1200, groups={4200})
    for mode in (0o460, 0o441, 0o444):
        unsafe_file = SimpleNamespace(st_mode=stat.S_IFREG | mode, st_uid=0, st_gid=4200, st_nlink=1)
        assert not update_events_module._file_accessible_by_runtime(unsafe_file, euid=1200, groups={4200})
    linked_record = SimpleNamespace(st_mode=stat.S_IFREG | 0o440, st_uid=0, st_gid=4200, st_nlink=2)
    assert not update_events_module._file_accessible_by_runtime(linked_record, euid=1200, groups={4200})
    assert update_events_module._parent_directory_trusted(
        SimpleNamespace(st_mode=stat.S_IFDIR | 0o750, st_uid=0, st_gid=4200), groups={4200}
    )
    assert not update_events_module._parent_directory_trusted(
        SimpleNamespace(st_mode=stat.S_IFDIR | 0o770, st_uid=0, st_gid=4200), groups={4200}
    )
    assert not update_events_module._parent_directory_trusted(
        SimpleNamespace(st_mode=stat.S_IFDIR | 0o750, st_uid=1200, st_gid=4200), groups={4200}
    )
    assert not update_events_module._parent_directory_trusted(
        SimpleNamespace(st_mode=stat.S_IFDIR | 0o751, st_uid=0, st_gid=4200), groups={4200}
    )
    assert not update_events_module._parent_directory_trusted(
        SimpleNamespace(st_mode=stat.S_IFDIR | 0o750, st_uid=0, st_gid=4300), groups={4200}
    )
