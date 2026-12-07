from __future__ import annotations

import asyncio

import httpx2
import pytest
from conftest import (
    TEST_SECRET,
    CallbackReceiver,
    modern_params,
    read_json,
    rpc,
    subscribe_event,
    wait_for,
)
from mcp import Client


@pytest.mark.asyncio
async def test_subscribe_verifies_callback_and_is_idempotent(server, callback_receiver: CallbackReceiver):
    async with httpx2.AsyncClient() as http:
        first = await subscribe_event(http, server.url, callback_receiver.url, request_id=1)
        assert first.status_code == 200
        payload = read_json(first)["result"]
        assert payload["id"].startswith("sub_")
        assert payload["refreshBefore"]
        assert payload["cursor"] is None
        assert payload["truncated"] is False

        second = await subscribe_event(http, server.url, callback_receiver.url, request_id=2)
        assert second.status_code == 200
        assert read_json(second)["result"]["id"] == payload["id"]

    assert len(callback_receiver.verifications) == 1
    verification = callback_receiver.verifications[0]
    assert verification["signature_valid"] is True
    assert verification["payload"]["type"] == "verification"
    assert verification["headers"]["x-mcp-subscription-id"] == payload["id"]

    row = server.application.runtime.db.fetchone("SELECT * FROM subscriptions WHERE id=?", (payload["id"],))
    assert row is not None
    assert row["active"] == 1
    assert TEST_SECRET.encode() not in row["secret_encrypted"]
    assert server.application.runtime.secret_box.decrypt(row["secret_encrypted"]) == TEST_SECRET


@pytest.mark.asyncio
async def test_task_completion_delivers_one_signed_event(server, callback_receiver: CallbackReceiver):
    async with httpx2.AsyncClient() as http:
        response = await subscribe_event(http, server.url, callback_receiver.url, request_id=1)
        subscription = read_json(response)["result"]

    async with Client(server.url) as client:
        task = (await client.call_tool("register_test_task", {"delay_seconds": 0.2})).structured_content

    delivered = await wait_for(lambda: callback_receiver.events or None)
    assert len(callback_receiver.events) == 1
    record = delivered[0]
    assert record["signature_valid"] is True
    payload = record["payload"]
    assert payload["name"] == "task.completed"
    assert payload["eventId"].startswith("evt_")
    assert payload["eventId"] == record["headers"]["webhook-id"]
    assert payload["cursor"] is None
    assert record["headers"]["x-mcp-subscription-id"] == subscription["id"]
    assert payload["data"]["task_id"] == task["task_id"]
    assert payload["data"]["status"] == "completed"
    assert payload["data"]["result_available"] is True

    # Duplicate completion attempts must not enqueue or send a second event.
    await server.application.runtime.tasks.complete_test_task(task["task_id"])
    await asyncio.sleep(0.3)
    assert len(callback_receiver.events) == 1, "the same event must not be delivered twice"

    row = server.application.runtime.db.fetchone(
        "SELECT status, attempts FROM webhook_deliveries WHERE event_id=?", (payload["eventId"],)
    )
    assert row["status"] == "delivered"
    assert row["attempts"] == 1


@pytest.mark.asyncio
async def test_terminal_delivery_recovers_after_transient_outbox_claim_failure(
    server, callback_receiver: CallbackReceiver, monkeypatch
):
    async with httpx2.AsyncClient() as http:
        response = await subscribe_event(http, server.url, callback_receiver.url, request_id=1)
        assert response.status_code == 200

    runtime = server.application.runtime
    claim_next = runtime.events._claim_next_delivery
    injected = False

    def fail_once_with_due_terminal_delivery():
        nonlocal injected
        if not injected:
            pending = runtime.db.fetchone(
                "SELECT 1 FROM webhook_deliveries d "
                "JOIN event_occurrences e ON e.event_id=d.event_id "
                "WHERE d.status='pending' AND e.name='task.completed' LIMIT 1"
            )
            if pending is not None:
                injected = True
                raise RuntimeError("injected transient outbox claim failure")
        return claim_next()

    monkeypatch.setattr(runtime.events, "_claim_next_delivery", fail_once_with_due_terminal_delivery)
    async with Client(server.url) as client:
        task = (await client.call_tool("register_test_task", {"delay_seconds": 0.1})).structured_content

    delivered = await wait_for(
        lambda: [event for event in callback_receiver.events if event["payload"]["name"] == "task.completed"] or None,
        timeout=10,
    )
    assert injected is True
    assert len(delivered) == 1
    assert delivered[0]["payload"]["data"]["task_id"] == task["task_id"]
    delivery = runtime.db.fetchone(
        "SELECT d.status, d.attempts FROM webhook_deliveries d "
        "JOIN event_occurrences e ON e.event_id=d.event_id "
        "WHERE e.name='task.completed' AND e.data_json LIKE ?",
        (f"%{task['task_id']}%",),
    )
    assert delivery["status"] == "delivered"
    assert delivery["attempts"] == 1


@pytest.mark.asyncio
async def test_unsubscribe_is_idempotent_and_stops_delivery(server, callback_receiver: CallbackReceiver):
    async with httpx2.AsyncClient() as http:
        subscribed = await subscribe_event(http, server.url, callback_receiver.url, request_id=1)
        assert subscribed.status_code == 200
        params = modern_params(
            {
                "name": "task.completed",
                "arguments": {},
                "delivery": {"mode": "webhook", "url": callback_receiver.url},
            }
        )
        first = await rpc(http, server.url, "events/unsubscribe", params, request_id=2)
        second = await rpc(http, server.url, "events/unsubscribe", params, request_id=3)
        assert first.status_code == 200
        assert second.status_code == 200

    async with Client(server.url) as client:
        task = (await client.call_tool("register_test_task", {"delay_seconds": 0.15})).structured_content
    await asyncio.sleep(0.6)
    assert task["task_id"]
    assert callback_receiver.events == []


@pytest.mark.asyncio
async def test_subscription_filter_limits_delivery(server, callback_receiver: CallbackReceiver):
    async with Client(server.url) as client:
        task_a = (await client.call_tool("register_test_task", {"delay_seconds": 1.5})).structured_content
        async with httpx2.AsyncClient() as http:
            response = await subscribe_event(
                http,
                server.url,
                callback_receiver.url,
                arguments={"task_id": task_a["task_id"]},
                request_id=1,
            )
            assert response.status_code == 200
        task_b = (await client.call_tool("register_test_task", {"delay_seconds": 0.15})).structured_content

    delivered = await wait_for(lambda: callback_receiver.events or None)
    await asyncio.sleep(0.5)
    assert len(callback_receiver.events) == 1
    assert delivered[0]["payload"]["data"]["task_id"] == task_a["task_id"]
    assert delivered[0]["payload"]["data"]["task_id"] != task_b["task_id"]


@pytest.mark.asyncio
async def test_failed_callback_verification_is_rejected(server):
    receiver = CallbackReceiver(challenge_echo="wrong")
    try:
        async with httpx2.AsyncClient() as http:
            response = await subscribe_event(http, server.url, receiver.url, request_id=1)
        assert response.status_code == 200
        error = read_json(response)["error"]
        assert error["code"] == -32015
        assert error["data"]["reason"] == "challenge_failed"
        assert server.application.runtime.db.scalar("SELECT COUNT(*) FROM subscriptions") == 0
    finally:
        receiver.close()


@pytest.mark.asyncio
async def test_invalid_secret_and_private_url_are_invalid_params(server, callback_receiver: CallbackReceiver):
    async with httpx2.AsyncClient() as http:
        bad_secret = await subscribe_event(
            http, server.url, callback_receiver.url, secret="not-a-webhook-secret", request_id=1
        )
        private_url = await subscribe_event(http, server.url, "https://127.0.0.1/callback", request_id=2)
    assert read_json(bad_secret)["error"]["code"] == -32602
    assert read_json(private_url)["error"]["code"] == -32602
    assert callback_receiver.verifications == []


@pytest.mark.asyncio
async def test_retry_then_delivery_succeeds(settings, server_factory):
    receiver = CallbackReceiver(fail_events=1)
    server = server_factory(settings)
    try:
        async with httpx2.AsyncClient() as http:
            response = await subscribe_event(http, server.url, receiver.url, request_id=1)
            assert response.status_code == 200
        async with Client(server.url) as client:
            await client.call_tool("register_test_task", {"delay_seconds": 0.1})
        await wait_for(lambda: receiver.events or None, timeout=10)
        assert len(receiver.events) == 1
        assert receiver.events[0]["signature_valid"] is True
    finally:
        receiver.close()
