from __future__ import annotations

import asyncio
import time

import httpx2
import pytest
from conftest import CallbackReceiver, read_json, subscribe_event, wait_for
from mcp import Client

from jarvis_core.db import Database


def read_rows(settings, query: str, parameters=()):
    database = Database(settings.database_path)
    database.open()
    try:
        return database.fetchall(query, parameters)
    finally:
        database.close()


@pytest.mark.asyncio
async def test_scheduled_task_and_subscription_recover_after_restart(settings, server_factory):
    receiver = CallbackReceiver()
    try:
        server = server_factory(settings)
        async with httpx2.AsyncClient() as http:
            response = await subscribe_event(http, server.url, receiver.url, request_id=1)
            assert response.status_code == 200
            subscription_id = read_json(response)["result"]["id"]

        async with Client(server.url) as client:
            task = (
                await client.call_tool("register_test_task", {"delay_seconds": 3.0, "label": "restart"})
            ).structured_content
        server.stop()

        rows = read_rows(settings, "SELECT id, status FROM tasks WHERE id=?", (task["task_id"],))
        assert rows and rows[0]["status"] == "scheduled"
        subs = read_rows(settings, "SELECT id, active FROM subscriptions WHERE id=?", (subscription_id,))
        assert subs and subs[0]["active"] == 1

        server_factory(settings)
        delivered = await wait_for(lambda: receiver.events or None, timeout=10)
        assert delivered[0]["signature_valid"] is True
        assert delivered[0]["payload"]["data"]["task_id"] == task["task_id"]
        assert delivered[0]["headers"]["x-mcp-subscription-id"] == subscription_id
    finally:
        receiver.close()


@pytest.mark.asyncio
async def test_pending_delivery_recovers_after_restart(settings, server_factory):
    receiver = CallbackReceiver(event_status=500)
    try:
        server = server_factory(settings)
        async with httpx2.AsyncClient() as http:
            response = await subscribe_event(http, server.url, receiver.url, request_id=1)
            assert response.status_code == 200

        async with Client(server.url) as client:
            task = (await client.call_tool("register_test_task", {"delay_seconds": 0.1})).structured_content

        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            rows = read_rows(
                settings,
                "SELECT status, attempts FROM webhook_deliveries d "
                "JOIN event_occurrences e ON e.event_id=d.event_id "
                "WHERE e.data_json LIKE ?",
                (f"%{task['task_id']}%",),
            )
            if rows and rows[0]["attempts"] >= 1:
                break
            await asyncio.sleep(0.03)
        else:
            raise AssertionError("delivery was never attempted")
        server.stop()

        receiver.event_status = 200
        server_factory(settings)
        delivered = await wait_for(lambda: receiver.events or None, timeout=10)
        assert delivered[0]["signature_valid"] is True
        assert delivered[0]["payload"]["data"]["task_id"] == task["task_id"]
    finally:
        receiver.close()
