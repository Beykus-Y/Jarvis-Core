"""ASGI shim that advertises the MCP Events capability.

The pinned Python SDK (``mcp`` 2.3.0) implements MCP 2026-07-28 and custom
JSON-RPC methods, but its protocol types do not yet contain the draft
``events`` server capability. This middleware adds only that capability to
``initialize`` and ``server/discover`` responses. All event methods still run
through the official SDK dispatcher; no JSON-RPC method handling is duplicated.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

logger = logging.getLogger(__name__)

_INTERCEPTED_METHODS = frozenset({"initialize", "server/discover"})


class EventsCapabilityMiddleware:
    def __init__(
        self,
        app: Callable[..., Awaitable[None]],
        *,
        path: str = "/mcp",
        max_request_body: int = 1024 * 1024,
    ) -> None:
        self.app = app
        self.path = path
        self.max_request_body = max_request_body

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") != "http" or scope.get("path") != self.path or scope.get("method") != "POST":
            await self.app(scope, receive, send)
            return

        body = bytearray()
        too_large = False
        while True:
            message = await receive()
            if message["type"] != "http.request":
                # Preserve unusual transports without consuming anything further.
                await self.app(scope, receive, send)
                return
            body.extend(message.get("body", b""))
            if len(body) > self.max_request_body:
                too_large = True
            if not message.get("more_body", False):
                break

        replay = _ReplayReceive(bytes(body), receive)
        method = None
        if not too_large:
            try:
                decoded = json.loads(body)
                if isinstance(decoded, dict):
                    method = decoded.get("method")
            except (ValueError, RecursionError):
                method = None
        if method not in _INTERCEPTED_METHODS:
            await self.app(scope, replay, send)
            return

        downstream_start: dict[str, Any] | None = None
        chunks: list[bytes] = []

        async def capture(message) -> None:
            nonlocal downstream_start
            if message["type"] == "http.response.start":
                downstream_start = message
            elif message["type"] == "http.response.body":
                chunks.append(message.get("body", b""))
                if not message.get("more_body", False):
                    return
            else:
                await send(message)

        await self.app(scope, replay, capture)
        if downstream_start is None:
            return
        raw = self._inject_response(b"".join(chunks), downstream_start)
        headers = [
            (name, value)
            for name, value in downstream_start.get("headers", [])
            if name.lower() not in {b"content-length", b"transfer-encoding"}
        ]
        headers.append((b"content-length", str(len(raw)).encode("ascii")))
        await send({"type": "http.response.start", "status": downstream_start["status"], "headers": headers})
        await send({"type": "http.response.body", "body": raw, "more_body": False})

    def _inject_response(self, raw: bytes, start: dict[str, Any]) -> bytes:
        headers = {name.lower(): value for name, value in start.get("headers", [])}
        if headers.get(b"content-encoding", b"identity").lower() not in {b"identity", b""}:
            return raw
        content_type = headers.get(b"content-type", b"").decode("latin-1").lower()
        try:
            if content_type.startswith("application/json"):
                return self._inject_json(raw)
            if content_type.startswith("text/event-stream"):
                return self._inject_sse(raw)
        except Exception:  # noqa: BLE001 - capability decoration must never break the transport
            logger.exception("Failed to add the MCP Events capability to an MCP response")
        return raw

    def _inject(self, payload: Any) -> Any:
        if isinstance(payload, list):
            for item in payload:
                self._inject(item)
            return payload
        if not isinstance(payload, dict):
            return payload
        result = payload.get("result")
        if isinstance(result, dict):
            capabilities = result.get("capabilities")
            if isinstance(capabilities, dict):
                capabilities.setdefault("events", {})
            elif capabilities is None:
                result["capabilities"] = {"events": {}}
        return payload

    def _inject_json(self, raw: bytes) -> bytes:
        try:
            payload = json.loads(raw)
        except (ValueError, RecursionError):
            return raw
        return json.dumps(self._inject(payload), separators=(",", ":"), ensure_ascii=False).encode("utf-8")

    def _inject_sse(self, raw: bytes) -> bytes:
        text = raw.decode("utf-8")
        separator = "\r\n\r\n" if "\r\n\r\n" in text else "\n\n"
        frames = text.split(separator)
        output: list[str] = []
        for frame in frames:
            lines = frame.split("\r\n") if "\r\n" in frame else frame.split("\n")
            changed = False
            for index, line in enumerate(lines):
                if line.startswith("data:"):
                    data = line[5:].lstrip()
                    try:
                        payload = json.loads(data)
                    except (ValueError, RecursionError):
                        continue
                    lines[index] = "data: " + json.dumps(
                        self._inject(payload), separators=(",", ":"), ensure_ascii=False
                    )
                    changed = True
            output.append(("\r\n" if "\r\n" in frame else "\n").join(lines) if changed else frame)
        return separator.join(output).encode("utf-8")


class _ReplayReceive:
    """Replay a consumed ASGI request body once, then defer to the original receive."""

    def __init__(self, body: bytes, original) -> None:
        self._body = body
        self._original = original
        self._sent = False

    async def __call__(self):
        if not self._sent:
            self._sent = True
            return {"type": "http.request", "body": self._body, "more_body": False}
        return await self._original()


class OAuthDiscoveryMiddleware:
    """Complete the OAuth discovery metadata emitted by the pinned SDK.

    - Protected-resource metadata must advertise the write scope in addition to
      the globally required read scope.
    - Authorization-server metadata must advertise the public-client ``none``
      method (supported by DCR) and RFC 9207 ``iss`` support (the login flow
      always returns ``iss``).
    """

    def __init__(
        self,
        app,
        *,
        protected_resource_path: str,
        authorization_server_path: str,
        scopes: list[str],
    ) -> None:
        self.app = app
        self.protected_resource_path = protected_resource_path
        self.authorization_server_path = authorization_server_path
        self.scopes = scopes

    async def __call__(self, scope, receive, send) -> None:
        path = scope.get("path")
        if (
            scope.get("type") != "http"
            or scope.get("method") != "GET"
            or path not in {self.protected_resource_path, self.authorization_server_path}
        ):
            await self.app(scope, receive, send)
            return

        start: dict[str, Any] | None = None
        chunks: list[bytes] = []

        async def capture(message) -> None:
            nonlocal start
            if message["type"] == "http.response.start":
                start = message
            elif message["type"] == "http.response.body":
                chunks.append(message.get("body", b""))
                if not message.get("more_body", False):
                    return
            else:
                await send(message)

        await self.app(scope, receive, capture)
        if start is None:
            return
        raw = b"".join(chunks)
        headers = {name.lower(): value for name, value in start.get("headers", [])}
        if headers.get(b"content-type", b"").startswith(b"application/json"):
            try:
                payload = json.loads(raw)
                if isinstance(payload, dict):
                    self._patch(payload, path)
                    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            except (ValueError, RecursionError):
                pass
        new_headers = [
            (name, value)
            for name, value in start.get("headers", [])
            if name.lower() not in {b"content-length", b"transfer-encoding"}
        ]
        new_headers.append((b"content-length", str(len(raw)).encode("ascii")))
        await send({"type": "http.response.start", "status": start["status"], "headers": new_headers})
        await send({"type": "http.response.body", "body": raw, "more_body": False})

    def _patch(self, payload: dict[str, Any], path: str) -> None:
        if path == self.protected_resource_path:
            payload["scopes_supported"] = self.scopes
            payload.setdefault("resource_name", "Jarvis Core")
        elif path == self.authorization_server_path:
            methods = payload.get("token_endpoint_auth_methods_supported")
            if not isinstance(methods, list):
                methods = []
            if "none" not in methods:
                methods.append("none")
            payload["token_endpoint_auth_methods_supported"] = methods
            payload["authorization_response_iss_parameter_supported"] = True


class AuthorizationResponseIssuerMiddleware:
    """Add RFC 9207 ``iss`` to SDK authorization error redirects.

    The SDK's provider path adds ``iss`` when the login flow succeeds, and the
    metadata advertises RFC 9207 support. Its internal error redirects omit the
    parameter, so this narrow middleware fills it in for redirect-form errors.
    """

    def __init__(self, app, *, path: str, issuer: str) -> None:
        self.app = app
        self.path = path
        self.issuer = issuer

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") != "http" or scope.get("path") != self.path:
            await self.app(scope, receive, send)
            return

        start: dict[str, Any] | None = None
        chunks: list[bytes] = []

        async def capture(message) -> None:
            nonlocal start
            if message["type"] == "http.response.start":
                start = message
            elif message["type"] == "http.response.body":
                chunks.append(message.get("body", b""))
                if not message.get("more_body", False):
                    return
            else:
                await send(message)

        await self.app(scope, receive, capture)
        if start is None:
            return
        headers = list(start.get("headers", []))
        status = int(start["status"])
        if 300 <= status < 400:
            headers = [self._rewrite_location(name, value) for name, value in headers]
        raw = b"".join(chunks)
        new_headers = [
            (name, value) for name, value in headers if name.lower() not in {b"content-length", b"transfer-encoding"}
        ]
        new_headers.append((b"content-length", str(len(raw)).encode("ascii")))
        await send({"type": "http.response.start", "status": status, "headers": new_headers})
        await send({"type": "http.response.body", "body": raw, "more_body": False})

    def _rewrite_location(self, name: bytes, value: bytes) -> tuple[bytes, bytes]:
        if name.lower() != b"location":
            return name, value
        location = value.decode("latin-1")
        parsed = urlsplit(location)
        query = parse_qsl(parsed.query, keep_blank_values=True)
        keys = {key for key, _ in query}
        if "error" in keys and "iss" not in keys:
            query.append(("iss", self.issuer))
            location = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(query), parsed.fragment))
        return name, location.encode("latin-1")
