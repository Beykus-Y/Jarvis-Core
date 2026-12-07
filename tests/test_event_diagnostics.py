from __future__ import annotations

import asyncio
import json
import sqlite3
import threading

import httpx2
import pytest
from conftest import TEST_SECRET, CallbackReceiver, make_settings, read_json, subscribe_event, wait_for
from mcp import Client

from jarvis_core.db import Database
from jarvis_core.delivery_diagnostics import DeliveryDiagnosticsUnavailable
from jarvis_core.events import EventService
from jarvis_core.maintenance import MaintenanceFenced, MaintenanceGate
from jarvis_core.secrets import SecretBox
from jarvis_core.timeutil import isoformat, utcnow
from jarvis_core.webhooks import WebhookPolicy


class _NoopDeliverySender:
    def __init__(self) -> None:
        self.policy = WebhookPolicy(allow_loopback_http=True)

    def verify_callback(self, **_kwargs) -> None:
        return None

    def send_event(self, **_kwargs):
        raise AssertionError("diagnostics tests must not perform webhook delivery")


def _open_event_service(settings):
    database = Database(settings.database_path)
    database.open()
    secret_box = SecretBox(settings.secret_key_path)
    secret_box.load()
    service = EventService(database, secret_box, _NoopDeliverySender(), settings)
    return database, service


@pytest.mark.asyncio
async def test_event_delivery_cancellation_releases_only_acquired_lease(settings, monkeypatch):
    database = Database(settings.database_path)
    database.open()
    secret_box = SecretBox(settings.secret_key_path)
    secret_box.load()
    maintenance = MaintenanceGate(settings.data_dir / "maintenance.sqlite3")
    maintenance.initialize()
    service = EventService(database, secret_box, _NoopDeliverySender(), settings, maintenance=maintenance)
    unrelated = maintenance.start_worker_activity("unrelated-task")
    inserted = threading.Event()
    release_acquire = threading.Event()
    start = maintenance.start_background_activity

    def delayed_start(name: str, *, allow_draining: bool = False) -> str:
        token = start(name, allow_draining=allow_draining)
        inserted.set()
        if not release_acquire.wait(timeout=5):
            raise AssertionError("test did not release the blocked SQLite acquire")
        return token

    monkeypatch.setattr(maintenance, "start_background_activity", delayed_start)
    try:
        dispatch = asyncio.create_task(service.dispatch_once())
        assert await asyncio.to_thread(inserted.wait, 2), "activity acquire did not reach its SQLite insert"
        dispatch.cancel()
        await asyncio.sleep(0)
        assert not dispatch.done(), "cancellation escaped before the in-flight lease acquire was resolved"

        release_acquire.set()
        with pytest.raises(asyncio.CancelledError):
            await dispatch

        assert maintenance.worker_activity_task_ids() == {"unrelated-task"}
        assert maintenance.worker_activity_count() == 1

        def reject_acquire(_name: str, *, allow_draining: bool = False) -> str:
            raise MaintenanceFenced("fixture fence")

        monkeypatch.setattr(maintenance, "start_background_activity", reject_acquire)
        assert await service.dispatch_once() is False
        assert maintenance.worker_activity_task_ids() == {"unrelated-task"}
    finally:
        release_acquire.set()
        maintenance.finish_worker_activity(unrelated)
        database.close()


async def _wait_for_task(client: Client, task_id: str, status: str = "completed") -> dict:
    deadline = asyncio.get_running_loop().time() + 10
    while asyncio.get_running_loop().time() < deadline:
        current = (await client.call_tool("get_task_status", {"task_id": task_id})).structured_content
        if current["status"] == status:
            return current
        await asyncio.sleep(0.02)
    raise AssertionError(f"Task {task_id} did not reach {status}")


async def _report(client: Client, task_id: str, run_id: str | None = None) -> dict:
    arguments = {"task_id": task_id}
    if run_id is not None:
        arguments["run_id"] = run_id
    return (await client.call_tool("get_task_event_delivery", arguments)).structured_content


async def _wait_for_sent_report(client: Client, task_id: str, *, timeout: float = 10.0) -> dict:
    deadline = asyncio.get_running_loop().time() + timeout
    latest = None
    while asyncio.get_running_loop().time() < deadline:
        latest = await _report(client, task_id)
        if (
            latest["event_found"]
            and latest["deliveries"]
            and all(delivery["status"] == "sent" for delivery in latest["deliveries"])
        ):
            return latest
        if latest["status"] == "abandoned":
            raise AssertionError(f"Event delivery was abandoned: {latest}")
        await asyncio.sleep(0.02)
    raise AssertionError(f"Event delivery did not reach sent state: {latest}")


@pytest.mark.asyncio
async def test_report_filters_by_task_id_and_shows_missing_delivery(server):
    receiver = CallbackReceiver()
    try:
        async with Client(server.url) as client:
            task_a = (await client.call_tool("register_test_task", {"delay_seconds": 0.4})).structured_content
            async with httpx2.AsyncClient() as http:
                response = await subscribe_event(
                    http,
                    server.url,
                    receiver.url,
                    arguments={"task_id": task_a["task_id"]},
                    request_id=1,
                )
                subscription_id = read_json(response)["result"]["id"]
            task_b = (await client.call_tool("register_test_task", {"delay_seconds": 0.1})).structured_content

            await wait_for(lambda: receiver.events or None, timeout=10)
            await _wait_for_task(client, task_b["task_id"])

            report_a = await _report(client, task_a["task_id"])
            report_b = await _report(client, task_b["task_id"])
    finally:
        receiver.close()

    assert report_a["status"] == "sent"
    assert report_a["dispatcher"]["scope"] == "serving_process"
    assert report_a["dispatcher"]["state"] == "running"
    assert report_a["event_found"] is True
    assert report_a["event"]["name"] == "task.completed"
    assert report_a["event"]["event_id"].startswith("evt_")
    assert report_a["event"]["occurred_at"].endswith("Z")
    assert len(report_a["deliveries"]) == 1
    sent = report_a["deliveries"][0]
    assert sent["subscription_id"] == subscription_id
    assert sent["status"] == "sent"
    assert sent["attempts"] == 1
    assert sent["last_attempt_at"] is None
    assert sent["delivery_state_updated_at"]
    assert sent["next_attempt_at"] is None
    assert sent["delivered_at"]
    assert sent["reason"] is None

    assert report_b["event"] is not None
    assert report_b["event_found"] is True
    assert report_b["event"]["event_id"] != report_a["event"]["event_id"]
    assert report_b["status"] == "not-subscribed"
    assert report_b["deliveries"] == []
    assert "dispatcher" not in report_b


@pytest.mark.asyncio
async def test_report_keeps_http_5xx_pending_with_next_attempt(settings, server_factory):
    paused = make_settings(
        settings,
        webhook_retry_base_seconds=60,
        webhook_retry_max_seconds=60,
    )
    receiver = CallbackReceiver(event_status=500)
    try:
        server = server_factory(paused)
        async with httpx2.AsyncClient() as http:
            response = await subscribe_event(http, server.url, receiver.url, request_id=1)
            assert response.status_code == 200
        async with Client(server.url) as client:
            task = (await client.call_tool("register_test_task", {"delay_seconds": 0.1})).structured_content
            await wait_for(lambda: receiver.event_attempts >= 1, timeout=10)
            report = await _report(client, task["task_id"])
    finally:
        receiver.close()

    assert report["status"] == "pending"
    delivery = report["deliveries"][0]
    assert delivery["status"] == "pending"
    assert delivery["attempts"] == 1
    assert delivery["reason"] == "http_500"
    assert delivery["last_attempt_at"] is None
    assert delivery["delivery_state_updated_at"]
    assert delivery["next_attempt_at"]
    assert delivery["delivered_at"] is None


@pytest.mark.asyncio
async def test_report_marks_abandoned_after_retry_budget(settings, server_factory):
    exhausted = make_settings(
        settings,
        webhook_max_attempts=1,
        webhook_retry_base_seconds=0.01,
        webhook_retry_max_seconds=0.01,
    )
    receiver = CallbackReceiver(event_status=500)
    try:
        server = server_factory(exhausted)
        async with httpx2.AsyncClient() as http:
            response = await subscribe_event(http, server.url, receiver.url, request_id=1)
            assert response.status_code == 200
        async with Client(server.url) as client:
            task = (await client.call_tool("register_test_task", {"delay_seconds": 0.1})).structured_content
            await wait_for(lambda: receiver.event_attempts >= 1, timeout=10)

            async def read_report() -> dict | None:
                current = await _report(client, task["task_id"])
                return current if current["status"] == "abandoned" else None

            deadline = asyncio.get_running_loop().time() + 10
            report = None
            while asyncio.get_running_loop().time() < deadline:
                report = await read_report()
                if report is not None:
                    break
                await asyncio.sleep(0.02)
            assert report is not None
    finally:
        receiver.close()

    delivery = report["deliveries"][0]
    assert delivery["status"] == "abandoned"
    assert delivery["attempts"] == 1
    assert delivery["reason"] == "retries_exhausted:http_500"
    assert delivery["next_attempt_at"] is None


@pytest.mark.asyncio
async def test_report_marks_sent_after_5xx_retry(settings, server_factory):
    receiver = CallbackReceiver(fail_events=1)
    try:
        server = server_factory(settings)
        async with httpx2.AsyncClient() as http:
            response = await subscribe_event(http, server.url, receiver.url, request_id=1)
            assert response.status_code == 200
        async with Client(server.url) as client:
            task = (await client.call_tool("register_test_task", {"delay_seconds": 0.1})).structured_content
            await wait_for(lambda: receiver.events or None, timeout=10)
            deadline = asyncio.get_running_loop().time() + 10
            report = await _report(client, task["task_id"])
            while report["status"] != "sent" and asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(0.02)
                report = await _report(client, task["task_id"])
    finally:
        receiver.close()

    assert report["status"] == "sent"
    delivery = report["deliveries"][0]
    assert delivery["status"] == "sent"
    assert delivery["attempts"] == 2
    assert delivery["reason"] is None
    assert delivery["delivered_at"]
    assert delivery["next_attempt_at"] is None


@pytest.mark.asyncio
async def test_report_is_stable_across_restart_on_temporary_sqlite(settings, server_factory):
    paused = make_settings(
        settings,
        webhook_retry_base_seconds=60,
        webhook_retry_max_seconds=60,
    )
    receiver = CallbackReceiver(event_status=500)
    try:
        first = server_factory(paused)
        async with httpx2.AsyncClient() as http:
            response = await subscribe_event(http, first.url, receiver.url, request_id=1)
            assert response.status_code == 200
        async with Client(first.url) as client:
            task = (await client.call_tool("register_test_task", {"delay_seconds": 0.1})).structured_content
            await wait_for(lambda: receiver.event_attempts >= 1, timeout=10)
            before = await _report(client, task["task_id"])
        first.stop()

        second = server_factory(paused)
        async with Client(second.url) as client:
            after = await _report(client, task["task_id"])
    finally:
        receiver.close()

    assert before["status"] == "pending"
    assert after["event"] == before["event"]
    assert after["deliveries"][0]["attempts"] == before["deliveries"][0]["attempts"]
    assert after["deliveries"][0]["next_attempt_at"] == before["deliveries"][0]["next_attempt_at"]
    assert after["status"] == "pending"


@pytest.mark.asyncio
async def test_report_is_principal_scoped_and_hides_sensitive_values(settings):
    database, service = _open_event_service(settings)
    task_id = "task_diagnostics_principal"
    try:
        alice = await service.subscribe(
            name="task.completed",
            arguments={},
            callback_url="http://127.0.0.1/alice-private-hook",
            secret=TEST_SECRET,
            ttl_ms=60_000,
            principal="alice",
        )
        bob = await service.subscribe(
            name="task.completed",
            arguments={},
            callback_url="http://127.0.0.1/bob-private-hook",
            secret=TEST_SECRET,
            ttl_ms=60_000,
            principal="bob",
        )
        completed_at = isoformat(utcnow())
        event_id = service.emit_event(
            "task.completed",
            {
                "task_id": task_id,
                "run_id": "run_alice",
                "status": "completed",
                "label": None,
                "completed_at": completed_at,
                "result_available": True,
                "message": "done",
            },
            occurred_at=completed_at,
        )
        database.execute(
            "UPDATE webhook_deliveries SET last_error=? WHERE event_id=? AND subscription_id=?",
            ("https://private.example/secret?token=abc", event_id, alice["id"]),
        )

        report = service.terminal_delivery_report(task_id=task_id, principal="alice")
        wrong_run = service.terminal_delivery_report(
            task_id=task_id,
            run_id="run_other",
            principal="alice",
        )
    finally:
        database.close()

    serialized = json.dumps(report, sort_keys=True)
    assert report["event"]["event_id"] == event_id
    assert report["event_found"] is True
    assert report["event"]["run_id"] == "run_alice"
    assert report["run_id"] == "run_alice"
    assert wrong_run["event"] is None
    assert wrong_run["event_found"] is False
    assert wrong_run["status"] == "not-subscribed"
    assert report["status"] == "pending"
    assert [delivery["subscription_id"] for delivery in report["deliveries"]] == [alice["id"]]
    assert bob["id"] not in serialized
    assert "bob-private-hook" not in serialized
    assert "alice-private-hook" not in serialized
    assert "private.example" not in serialized
    assert "token=abc" not in serialized
    assert TEST_SECRET not in serialized
    assert report["deliveries"][0]["reason"] == "delivery_failed"


@pytest.mark.asyncio
async def test_report_distinguishes_event_absence_from_no_own_deliveries(settings):
    database, service = _open_event_service(settings)
    try:
        absent = service.terminal_delivery_report(task_id="task_without_terminal_event", principal="alice")
        completed_at = isoformat(utcnow())
        event_id = service.emit_event(
            "task.completed",
            {
                "task_id": "task_without_own_delivery",
                "run_id": "run_without_own_delivery",
                "status": "completed",
                "label": None,
                "completed_at": completed_at,
                "result_available": True,
                "message": "done",
            },
            occurred_at=completed_at,
        )
        no_delivery = service.terminal_delivery_report(task_id="task_without_own_delivery", principal="alice")
    finally:
        database.close()

    assert absent["event"] is None
    assert absent["event_found"] is False
    assert absent["status"] == "not-subscribed"
    assert no_delivery["event"]["event_id"] == event_id
    assert no_delivery["event_found"] is True
    assert no_delivery["status"] == "not-subscribed"
    assert no_delivery["deliveries"] == []


@pytest.mark.asyncio
async def test_json1_failure_fails_closed_without_outbox_scan(settings, monkeypatch):
    database, service = _open_event_service(settings)
    try:

        def json1_unavailable(*_args, **_kwargs):
            raise sqlite3.OperationalError("no such function: json_extract")

        def unexpected_scan(*_args, **_kwargs):
            pytest.fail("diagnostics must not scan historical events into memory")

        monkeypatch.setattr(database, "fetchone", json1_unavailable)
        monkeypatch.setattr(database, "fetchall", unexpected_scan)
        with pytest.raises(DeliveryDiagnosticsUnavailable):
            service.terminal_delivery_report(task_id="task_json1_unavailable", principal="alice")
    finally:
        database.close()


@pytest.mark.asyncio
async def test_report_does_not_emit_duplicate_event(server, callback_receiver: CallbackReceiver):
    async with httpx2.AsyncClient() as http:
        response = await subscribe_event(http, server.url, callback_receiver.url, request_id=1)
        assert response.status_code == 200
    async with Client(server.url) as client:
        task = (await client.call_tool("register_test_task", {"delay_seconds": 0.1})).structured_content
        first = await _wait_for_sent_report(client, task["task_id"])
        await server.application.runtime.tasks.complete_test_task(task["task_id"])
        second = await _report(client, task["task_id"])

    assert first["event"]["event_id"] == second["event"]["event_id"]
    assert len(first["deliveries"]) == len(second["deliveries"]) == 1
    assert first["deliveries"][0]["status"] == "sent"
    assert second["deliveries"][0]["status"] == "sent"
    assert len(callback_receiver.events) == 1


@pytest.mark.asyncio
async def test_report_distinguishes_unclaimed_in_flight_and_retry(settings, monkeypatch):
    database, service = _open_event_service(settings)
    task_id = "task_diagnostics_dispatcher"
    try:
        await service.subscribe(
            name="task.completed",
            arguments={},
            callback_url="http://127.0.0.1/own-hook",
            secret=TEST_SECRET,
            ttl_ms=60_000,
            principal="alice",
        )
        service.emit_event("task.completed", {"task_id": task_id})
        pending = service.terminal_delivery_report(task_id=task_id, principal="alice")
        assert pending["dispatcher"]["state"] == "not_running"
        assert "dispatcher" not in service.terminal_delivery_report(task_id=task_id, principal="bob")
        assert pending["deliveries"][0]["pending_phase"] == "awaiting_dispatch"
        assert pending["deliveries"][0]["last_attempt_at"] is None

        claimed = asyncio.Event()
        release = asyncio.Event()

        async def hold_delivery(delivery):
            claimed.set()
            await release.wait()
            service._retry_delivery(delivery, utcnow(), "http_503")

        monkeypatch.setattr(service, "_deliver", hold_delivery)
        await service.start_worker()
        await asyncio.wait_for(claimed.wait(), timeout=2)
        in_flight = service.terminal_delivery_report(task_id=task_id, principal="alice")
        dispatcher = in_flight["dispatcher"]
        assert dispatcher["scope"] == "serving_process"
        assert dispatcher["state"] == "running"
        assert dispatcher["last_iteration_started_at"]
        assert dispatcher["last_iteration_finished_at"] is None
        row = in_flight["deliveries"][0]
        assert row["pending_phase"] == "in_flight"
        assert row["last_attempt_at"] == row["delivery_state_updated_at"]

        release.set()
        await asyncio.sleep(0)
        await service.stop_worker()
        retry = service.terminal_delivery_report(task_id=task_id, principal="alice")
        assert retry["dispatcher"]["state"] == "not_running"
        assert retry["dispatcher"]["last_iteration_finished_at"]
        assert retry["deliveries"][0]["pending_phase"] == "retry_scheduled"
        assert retry["deliveries"][0]["reason"] == "http_503"
        assert retry["deliveries"][0]["last_attempt_at"] is None
    finally:
        await service.stop_worker()
        database.close()


@pytest.mark.asyncio
async def test_report_exposes_only_fixed_dispatch_error_code(settings, monkeypatch):
    database, service = _open_event_service(settings)
    task_id = "task_diagnostics_dispatch_error"
    try:
        await service.subscribe(
            name="task.completed",
            arguments={},
            callback_url="http://127.0.0.1/own-hook",
            secret=TEST_SECRET,
            ttl_ms=60_000,
            principal="alice",
        )
        service.emit_event("task.completed", {"task_id": task_id})
        failed = asyncio.Event()

        async def dispatch_error():
            failed.set()
            raise RuntimeError("https://private.example/path?secret=token")

        monkeypatch.setattr(service, "dispatch_once", dispatch_error)
        await service.start_worker()
        await asyncio.wait_for(failed.wait(), timeout=2)
        report = service.terminal_delivery_report(task_id=task_id, principal="alice")
        assert report["dispatcher"]["state"] == "running"
        assert report["dispatcher"]["last_error_at"]
        assert report["dispatcher"]["last_error"] == "dispatch_iteration_failed"
        assert "private.example" not in json.dumps(report)
        assert report["deliveries"][0]["reason"] is None
        assert report["deliveries"][0]["attempts"] == 0
    finally:
        await service.stop_worker()
        database.close()
