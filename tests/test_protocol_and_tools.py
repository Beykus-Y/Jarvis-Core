from __future__ import annotations

import asyncio

import httpx2
import pytest
from conftest import make_settings, modern_params, read_json, rpc
from mcp import Client

from jarvis_core.auth import READ_SCOPE
from jarvis_core.server import _tool_meta


def test_diagnostics_tool_meta_uses_read_scope():
    metadata = _tool_meta("oauth", [READ_SCOPE])
    assert metadata["securitySchemes"][0]["scopes"] == [READ_SCOPE]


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
        assert ping["version"] == "0.2.0"

        info = (await client.call_tool("get_server_info")).structured_content
        assert info["protocol_versions"]["latest"] == "2026-07-28"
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
