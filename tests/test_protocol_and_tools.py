from __future__ import annotations

import asyncio
from urllib.parse import parse_qs, urlparse

import httpx2
import pytest
from conftest import make_settings, modern_params, read_json, rpc
from mcp import Client

import jarvis_core.self_update as self_update_module
from jarvis_core import __version__
from jarvis_core.auth import READ_SCOPE
from jarvis_core.self_update import ReleaseCandidate, _render_confirm_page
from jarvis_core.server import _tool_meta


def test_diagnostics_tool_meta_uses_read_scope():
    metadata = _tool_meta("oauth", [READ_SCOPE])
    assert metadata["securitySchemes"][0]["scopes"] == [READ_SCOPE]


@pytest.mark.asyncio
async def test_request_core_update_rejects_coercion_through_real_mcp_tool(server, monkeypatch):
    class FixedReleaseSource:
        def resolve_release(self, _target):
            return ReleaseCandidate(
                tag="v0.2.7",
                commit="d" * 40,
                asset_name="jarvis-core-offline-" + "d" * 40 + ".tar.zst",
                asset_sha256="e" * 64,
                updater_asset_name=None,
                updater_asset_sha256=None,
                published_at="",
                html_url="https://example.invalid/release",
            )

    monkeypatch.setattr(
        self_update_module,
        "get_installed_identity",
        lambda: {"core": {"commit": "c" * 40, "version": "0.2.6"}},
    )
    manager = server.application.runtime.self_update
    manager.release_source = FixedReleaseSource()
    async with Client(server.url) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        schema = tools["request_core_update"].input_schema
        slot_schema = schema["properties"]["worker_slots"]
        schema_text = str(slot_schema)
        assert "integer" in schema_text
        for invalid in (True, 2.0, "2"):
            result = await client.call_tool("request_core_update", {"target": "latest", "worker_slots": invalid})
            assert result.is_error
        assert not list(manager.pending_dir.glob("*.json"))

        accepted = await client.call_tool("request_core_update", {"target": "latest", "worker_slots": 2})
        assert accepted.is_error is False
        assert accepted.structured_content["worker_slots"] == 2
        assert len(list(manager.pending_dir.glob("*.json"))) == 1

        for invalid_target in (
            "latest@slots=2",
            "v0.2.7@slots=",
            "v00.2.7@slots=2",
            "v0.2.7@slots=2;command=anything",
        ):
            result = await client.call_tool("request_core_update", {"target": invalid_target})
            assert result.is_error
        mixed = await client.call_tool("request_core_update", {"target": "v0.2.7@slots=2", "worker_slots": 2})
        assert mixed.is_error
        assert len(list(manager.pending_dir.glob("*.json"))) == 1

        target_only = await client.call_tool("request_core_update", {"target": "v0.2.7@slots=2"})
        assert target_only.is_error is False
        payload = target_only.structured_content
        assert payload["release_tag"] == "v0.2.7"
        assert payload["commit"] == "d" * 40
        assert payload["worker_slots"] == 2
        confirmation_query = parse_qs(urlparse(payload["confirm_url"]).query)
        pending = manager.load_pending(payload["update_id"], confirmation_query["token"][0])
        assert pending is not None
        assert pending["release_tag"] == "v0.2.7"
        assert pending["commit"] == "d" * 40
        assert pending["worker_slots"] == 2
        confirmation_page = _render_confirm_page(record=pending, confirm_token=confirmation_query["token"][0])
        assert b"Worker slots</dt><dd>2" in confirmation_page.body
        assert (b"d" * 40) in confirmation_page.body


@pytest.mark.asyncio
async def test_modern_discover_advertises_events_capability(server):
    async with httpx2.AsyncClient() as http:
        response = await rpc(http, server.url, "server/discover", modern_params(), request_id=1)
    assert response.status_code == 200
    payload = read_json(response)
    result = payload["result"]
    assert result["supportedVersions"] == ["2026-07-28"]
    assert result["capabilities"]["events"] == {}
    assert "tools" in result["capabilities"]


@pytest.mark.asyncio
async def test_legacy_initialize_advertises_events_capability(server):
    async with httpx2.AsyncClient() as http:
        response = await rpc(
            http,
            server.url,
            "initialize",
            {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "pytest-legacy", "version": "1.0"},
            },
            modern=False,
            request_id=1,
        )
    assert response.status_code == 200
    payload = read_json(response)
    assert payload["result"]["protocolVersion"] == "2025-11-25"
    assert payload["result"]["capabilities"]["events"] == {}
    assert "tools" in payload["result"]["capabilities"]


@pytest.mark.asyncio
async def test_modern_client_tools_lifecycle(server):
    async with Client(server.url) as client:
        assert client.protocol_version == "2026-07-28"
        listed_tools = (await client.list_tools()).tools
        tools = {tool.name: tool for tool in listed_tools}
        assert {
            "ping",
            "get_server_info",
            "register_test_task",
            "get_task_status",
            "get_task_result",
            "get_task_event_delivery",
            "prepare_update",
            "list_agent_executors",
            "list_agent_models",
            "start_agent_task",
            "get_agent_task_status",
            "get_agent_task_result",
            "get_agent_task_log",
            "cancel_agent_task",
            "list_active_agent_tasks",
            "get_agent_limits",
            "get_agent_preflight",
        } <= set(tools)
        diagnostics_scheme = tools["get_task_event_delivery"].meta["securitySchemes"][0]
        assert diagnostics_scheme == {"type": "noauth"}
        prepare_update_tool = tools["prepare_update"]
        assert prepare_update_tool.annotations.read_only_hint is True
        assert prepare_update_tool.annotations.destructive_hint is False
        assert "begin_maintenance" not in tools
        assert "resume_maintenance" not in tools

        ping = (await client.call_tool("ping")).structured_content
        assert ping["status"] == "ok"
        assert ping["version"] == __version__
        assert ping["installed"]["core"]["version"] != "unknown"
        assert ping["installed"]["core"]["commit"] == "unknown"

        info = (await client.call_tool("get_server_info")).structured_content
        assert info["protocol_versions"]["latest"] == "2026-07-28"
        assert info["installed"] == ping["installed"]
        assert info["capabilities"]["events"]["supported"] is True
        assert info["execution"]["real_ai_models"] is False
        assert info["execution"]["arbitrary_shell"] is False
        assert "get_maintenance_status" in info["capabilities"]["tools"]
        assert "begin_maintenance" not in info["capabilities"]["tools"]
        assert "resume_maintenance" not in info["capabilities"]["tools"]
        assert "executors" in info["execution"]["agent_runtime"]
        assert "control_data_dir" not in str(info["execution"]["agent_runtime"])
        assert "prepare_update" in info["capabilities"]["tools"]
        update_plan = (
            await client.call_tool(
                "prepare_update",
                {"commit": "a" * 40},
            )
        ).structured_content
        assert update_plan["status"] == "blocked"
        assert update_plan["ready_to_apply"] is False
        assert update_plan["apply"]["implemented"] is False
        assert update_plan["manifest"]["state"] == "missing"
        assert update_plan["verified"]["ci"] == "not_performed"
        rejected_plan = (await client.call_tool("prepare_update", {"commit": "DEV"})).structured_content
        assert rejected_plan["status"] == "rejected"
        preflight = (
            await client.call_tool(
                "get_agent_preflight",
                {"project": "not-configured", "model": "opencode/model-not-configured"},
            )
        ).structured_content
        assert preflight["request"]["project"] == "not-configured"
        assert preflight["model"]["allowed"] is False
        assert preflight["billing"]["cli_cost_usd_is_confirmed_charge"] is False

        task = (
            await client.call_tool("register_test_task", {"delay_seconds": 0.2, "label": "smoke"})
        ).structured_content
        assert task["status"] == "scheduled"

        deadline = asyncio.get_running_loop().time() + 8
        status = None
        while asyncio.get_running_loop().time() < deadline:
            status = (await client.call_tool("get_task_status", {"task_id": task["task_id"]})).structured_content
            if status["status"] == "completed":
                break
            await asyncio.sleep(0.03)
        assert status is not None and status["status"] == "completed"
        assert status["event_emitted"] is True

        result = (await client.call_tool("get_task_result", {"task_id": task["task_id"]})).structured_content
        assert result["available"] is True
        assert result["result"]["simulated"] is True
        assert result["result"]["label"] == "smoke"


@pytest.mark.asyncio
async def test_update_tools_compare_candidate_with_installed_identity_without_network(server, monkeypatch):
    installed = {
        "core": {"version": "0.2.4", "commit": "a" * 40, "identity_status": "installed_manifest"},
        "updater": {"version": "unknown", "commit": "unknown", "identity_status": "missing_or_invalid_manifest"},
    }
    monkeypatch.setattr(self_update_module, "get_installed_identity", lambda: installed)

    class FixedReleaseSource:
        def resolve_release(self, _target):
            return ReleaseCandidate(
                tag="v0.2.4",
                commit="a" * 40,
                asset_name="jarvis-core-offline-" + "a" * 40 + ".tar.zst",
                asset_sha256="b" * 64,
                updater_asset_name=None,
                updater_asset_sha256=None,
                published_at="",
                html_url="https://example.invalid/release",
            )

    server.application.runtime.self_update.release_source = FixedReleaseSource()
    async with Client(server.url) as client:
        check = (await client.call_tool("check_core_updates", {"target": "latest"})).structured_content
        assert check["installed"] == installed
        assert check["current_version"] == "0.2.4"
        assert check["candidate_is_installed"] is True
        assert check["update_available"] is False
        assert check["candidate"] is None
        assert check["latest_release"]["commit"] == "a" * 40
        status = (await client.call_tool("get_core_update_status")).structured_content
        assert status["installed"] == installed
        assert status["current_version"] == "0.2.4"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("installed_version", "installed_commit", "release_tag", "expected_candidate", "expected_available", "reason"),
    [
        ("0.2.3", "a" * 40, "v0.2.4", True, True, None),
        ("0.2.5", "a" * 40, "v0.2.4", False, False, "installed_version_newer"),
        ("0.2.4", "unknown", "v0.2.4", False, None, None),
        ("0.2.4", "a" * 40, "v0.2.5", True, True, None),
    ],
)
async def test_update_check_handles_unknown_mismatched_and_newer_installed_identity(
    server,
    monkeypatch,
    installed_version,
    installed_commit,
    release_tag,
    expected_candidate,
    expected_available,
    reason,
):
    installed = {
        "core": {"version": installed_version, "commit": installed_commit, "identity_status": "installed_manifest"},
        "updater": {"version": "unknown", "commit": "unknown", "identity_status": "missing_or_invalid_manifest"},
    }
    monkeypatch.setattr(self_update_module, "get_installed_identity", lambda: installed)

    class FixedReleaseSource:
        def resolve_release(self, _target):
            return ReleaseCandidate(
                tag=release_tag,
                commit="c" * 40,
                asset_name="jarvis-core-offline-" + "c" * 40 + ".tar.zst",
                asset_sha256="b" * 64,
                updater_asset_name=None,
                updater_asset_sha256=None,
                published_at="",
                html_url="https://example.invalid/release",
            )

    server.application.runtime.self_update.release_source = FixedReleaseSource()
    async with Client(server.url) as client:
        check = (await client.call_tool("check_core_updates", {"target": "latest"})).structured_content
    assert (check["candidate"] is not None) is expected_candidate
    assert check["update_available"] is expected_available
    assert check["update_suppressed_reason"] == reason
    assert check["latest_release"]["commit"] == "c" * 40


@pytest.mark.asyncio
async def test_legacy_client_handshake_works(server):
    async with Client(server.url, mode="legacy") as client:
        assert client.protocol_version == "2025-11-25"
        assert (await client.call_tool("ping")).structured_content["status"] == "ok"


@pytest.mark.asyncio
async def test_legacy_events_methods_work_after_initialize(server):
    async with httpx2.AsyncClient() as http:
        initialize = await rpc(
            http,
            server.url,
            "initialize",
            {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "pytest-legacy", "version": "1.0"},
            },
            modern=False,
            request_id=1,
        )
        session_id = initialize.headers.get("mcp-session-id")
        assert session_id
        initialized = await http.post(
            server.url,
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
            headers={
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
                "Mcp-Session-Id": session_id,
            },
        )
        assert initialized.status_code in {200, 202}
        listed = await rpc(
            http,
            server.url,
            "events/list",
            {},
            modern=False,
            request_id=2,
            session_id=session_id,
        )
    assert listed.status_code == 200
    assert read_json(listed)["result"]["events"][0]["name"] == "task.completed"


@pytest.mark.asyncio
async def test_unknown_task_returns_tool_error(server):
    async with Client(server.url) as client:
        result = await client.call_tool("get_task_status", {"task_id": "task_missing"})
        assert result.is_error is True
        assert "Task not found" in result.content[0].text


@pytest.mark.asyncio
async def test_events_list_contract(server):
    async with httpx2.AsyncClient() as http:
        response = await rpc(
            http,
            server.url,
            "events/list",
            modern_params(),
            request_id=1,
        )
    assert response.status_code == 200
    result = read_json(response)["result"]
    names = {event["name"] for event in result["events"]}
    assert names == {
        "task.completed",
        "task.started",
        "task.failed",
        "task.cancelled",
        "task.interrupted",
        "update.terminal",
    }
    completed = next(event for event in result["events"] if event["name"] == "task.completed")
    assert completed["delivery"] == ["webhook"]
    assert completed["inputSchema"]["additionalProperties"] is False
    assert "task_id" in completed["payloadSchema"]["properties"]
    update = next(event for event in result["events"] if event["name"] == "update.terminal")
    assert update["inputSchema"]["additionalProperties"] is False
    assert set(update["payloadSchema"]["properties"]) == {
        "update_id",
        "commit",
        "status",
        "timestamps",
        "health",
        "rollback",
    }
    assert update["payloadSchema"]["additionalProperties"] is False


@pytest.mark.asyncio
async def test_settings_reject_non_loopback(settings):
    with pytest.raises(Exception, match="127.0.0.1"):
        make_settings(settings, host="0.0.0.0")
