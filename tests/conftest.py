from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import socket
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx2
import pytest
import uvicorn

from jarvis_core.app import JarvisApplication, create_application
from jarvis_core.config import Settings

TEST_SECRET_BYTES = b"0123456789abcdef0123456789abcdef"
TEST_SECRET = "whsec_" + base64.b64encode(TEST_SECRET_BYTES).decode("ascii")


def modern_meta() -> dict[str, Any]:
    return {
        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
        "io.modelcontextprotocol/clientCapabilities": {},
    }


def modern_params(params: dict[str, Any] | None = None) -> dict[str, Any]:
    value = dict(params or {})
    value["_meta"] = modern_meta()
    return value


class RunningServer:
    def __init__(self, application: JarvisApplication | Callable[[int], JarvisApplication]) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", 0))
        sock.listen(128)
        self._sock = sock
        self.port = sock.getsockname()[1]
        self.application = application(self.port) if callable(application) else application
        self._server = uvicorn.Server(
            uvicorn.Config(self.application.app, log_level="error", access_log=False, lifespan="on")
        )
        self._thread = threading.Thread(
            target=self._server.run, kwargs={"sockets": [sock]}, daemon=True, name="jarvis-test-server"
        )
        self._thread.start()
        deadline = time.monotonic() + 10
        while not self._server.started and time.monotonic() < deadline:
            time.sleep(0.02)
        if not self._server.started:
            raise RuntimeError("Test MCP server did not start")

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def url(self) -> str:
        return self.base_url + "/mcp"

    def stop(self) -> None:
        if not self._thread.is_alive():
            return
        self._server.should_exit = True
        self._thread.join(timeout=10)
        if self._thread.is_alive():
            raise RuntimeError("Test MCP server did not stop")
        self._sock.close()


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        data_dir=tmp_path / "state",
        allow_loopback_http_webhooks=True,
        webhook_retry_base_seconds=0.01,
        webhook_retry_max_seconds=0.05,
        event_worker_poll_seconds=0.01,
    )


@pytest.fixture
def server_factory():
    running: list[RunningServer] = []

    def start(settings: Settings, *, public_url_from_bind: bool = False) -> RunningServer:
        if public_url_from_bind:

            def build(port: int) -> JarvisApplication:
                bound = replace(
                    settings,
                    port=port,
                    public_base_url=f"http://127.0.0.1:{port}",
                )
                return create_application(bound)

            server = RunningServer(build)
        else:
            server = RunningServer(create_application(settings))
        running.append(server)
        return server

    yield start
    for server in running:
        with suppress(RuntimeError):
            server.stop()


@pytest.fixture
def server(settings: Settings, server_factory) -> RunningServer:
    return server_factory(settings)


def _verify_standard_webhook(secret: str, headers: dict[str, str], body: bytes) -> bool:
    key = base64.b64decode(secret.removeprefix("whsec_"))
    webhook_id = headers["webhook-id"]
    timestamp = headers["webhook-timestamp"]
    signed = f"{webhook_id}.{timestamp}.".encode() + body
    expected = base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()
    candidates = headers["webhook-signature"].split()
    return any(candidate == "v1," + expected for candidate in candidates)


class CallbackReceiver:
    """Local callback endpoint used to exercise real signed deliveries."""

    def __init__(
        self,
        secret: str = TEST_SECRET,
        *,
        challenge_echo: str = "correct",
        event_status: int = 200,
        fail_events: int = 0,
    ) -> None:
        self.secret = secret
        self.challenge_echo = challenge_echo
        self.event_status = event_status
        self.fail_events = fail_events
        self.event_attempts = 0
        self.requests: list[dict[str, Any]] = []
        self.verifications: list[dict[str, Any]] = []
        self.events: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        receiver = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length)
                headers = {key.lower(): value for key, value in self.headers.items()}
                payload = json.loads(body)
                valid = "webhook-signature" in headers and _verify_standard_webhook(receiver.secret, headers, body)
                record = {
                    "headers": headers,
                    "body": body,
                    "payload": payload,
                    "signature_valid": valid,
                }
                with receiver._lock:
                    receiver.requests.append(record)
                if payload.get("type") == "verification":
                    with receiver._lock:
                        receiver.verifications.append(record)
                    if receiver.challenge_echo == "correct":
                        response = json.dumps({"challenge": payload.get("challenge")}).encode()
                        status = 200
                    elif receiver.challenge_echo == "wrong":
                        response = b'{"challenge":"not-the-same-value"}'
                        status = 200
                    else:
                        response = b"{}"
                        status = 400
                else:
                    with receiver._lock:
                        receiver.event_attempts += 1
                        fail = receiver.event_attempts <= receiver.fail_events
                        if not fail:
                            receiver.events.append(record)
                    response = b'{"ok":true}'
                    status = 500 if fail else receiver.event_status
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(response)))
                self.end_headers()
                self.wfile.write(response)

            def log_message(self, *_args) -> None:
                return

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._httpd.server_address[1]}/mcp-events/callback"

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)


@pytest.fixture
def callback_receiver():
    receiver = CallbackReceiver()
    yield receiver
    receiver.close()


async def rpc(
    http: httpx2.AsyncClient,
    url: str,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    modern: bool = True,
    request_id: int = 1,
    session_id: str | None = None,
    extra_headers: dict[str, str] | None = None,
) -> httpx2.Response:
    body: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        body["params"] = params
    headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }
    if modern:
        headers["Mcp-Protocol-Version"] = "2026-07-28"
        headers["Mcp-Method"] = method
    if session_id:
        headers["Mcp-Session-Id"] = session_id
    if extra_headers:
        headers.update(extra_headers)
    return await http.post(url, json=body, headers=headers)


async def wait_for(predicate, *, timeout: float = 8.0, interval: float = 0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        await asyncio.sleep(interval)
    raise AssertionError("Condition was not met before timeout")


def read_json(response: httpx2.Response) -> dict[str, Any]:
    content_type = response.headers.get("content-type", "")
    if content_type.startswith("text/event-stream"):
        for line in response.text.splitlines():
            if line.startswith("data:"):
                return json.loads(line[5:].strip())
        raise AssertionError(f"No SSE data frame in response: {response.text!r}")
    return response.json()


async def subscribe_event(
    http: httpx2.AsyncClient,
    url: str,
    callback_url: str,
    *,
    arguments: dict[str, Any] | None = None,
    secret: str = TEST_SECRET,
    ttl_ms: int | None = 60_000,
    request_id: int = 10,
    modern: bool = True,
) -> httpx2.Response:
    params = {
        "name": "task.completed",
        "arguments": arguments or {},
        "delivery": {"mode": "webhook", "url": callback_url, "secret": secret},
    }
    if ttl_ms is not None:
        params["ttlMs"] = ttl_ms
    if modern:
        params = modern_params(params)
    return await rpc(http, url, "events/subscribe", params, modern=modern, request_id=request_id)


def make_settings(base: Settings, **changes) -> Settings:
    return replace(base, **changes)
