from __future__ import annotations

import json

from jarvis_core.capabilities import EventsCapabilityMiddleware


def make_middleware() -> EventsCapabilityMiddleware:
    async def app(_scope, _receive, _send):
        raise AssertionError("not used")

    return EventsCapabilityMiddleware(app)


def test_json_initialize_capability_is_added():
    middleware = make_middleware()
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "protocolVersion": "2025-11-25",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "jarvis-core", "version": "0.1.0"},
        },
    }
    raw = json.dumps(payload).encode()
    result = json.loads(middleware._inject_json(raw))
    assert result["result"]["capabilities"]["events"] == {}
    assert "tools" in result["result"]["capabilities"]


def test_sse_discover_capability_is_added():
    middleware = make_middleware()
    frame = {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "resultType": "complete",
            "supportedVersions": ["2026-07-28"],
            "capabilities": {"tools": {}},
        },
    }
    raw = f"event: message\ndata: {json.dumps(frame)}\n\n".encode()
    result = middleware._inject_sse(raw).decode()
    assert '"events":{}' in result
    assert '"tools":{}' in result
    assert result.startswith("event: message")


def test_non_rpc_json_is_left_unchanged():
    middleware = make_middleware()
    raw = b'{"hello":"world"}'
    assert middleware._inject_json(raw) == raw
