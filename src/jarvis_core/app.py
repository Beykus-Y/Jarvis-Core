"""Application factory: official MCP SDK, OAuth resource server, Events shim."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from mcp.server import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import JSONResponse

from . import __version__
from .agents.tools import register_agent_tools
from .auth import ALLOWED_SCOPES, build_auth_settings, register_login_route
from .capabilities import (
    AuthorizationResponseIssuerMiddleware,
    EventsCapabilityMiddleware,
    OAuthDiscoveryMiddleware,
)
from .config import Settings
from .maintenance import MaintenanceError, MaintenanceFenced
from .panel import OwnerPanel
from .runtime import JarvisRuntime
from .self_update import register_update_confirm_route
from .server import register_event_methods, register_tools

logger = logging.getLogger(__name__)

INSTRUCTIONS = (
    "Jarvis Core is the local execution layer; the external Jarvis orchestrator makes model/task decisions. "
    "Use ping to verify availability and get_server_info to inspect versions and capabilities. "
    "register_test_task creates only a safe simulated task; it never runs AI models, shell commands, or "
    "file access. Poll get_task_status, then read get_task_result when completed. Background updates use "
    "native MCP Events; task.completed is delivered over signed webhooks. Real OpenCode tasks run in a "
    "separate supervisor process and are inspected with the agent task tools. Authorization uses OAuth "
    "when enabled."
)


class OAuthMaintenanceFence:
    """Serialize OAuth write endpoints with maintenance transitions."""

    _WRITE_PATHS = {"/authorize", "/token", "/register", "/revoke", "/oauth/login", "/oauth/update-confirm"}

    def __init__(self, app: Any, runtime: JarvisRuntime) -> None:
        self.app = app
        self.runtime = runtime

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http" or scope.get("path") not in self._WRITE_PATHS:
            await self.app(scope, receive, send)
            return
        try:
            async with self.runtime.maintenance.async_admission():
                await self.app(scope, receive, send)
        except (MaintenanceFenced, MaintenanceError):
            response = JSONResponse({"error": "maintenance_fenced"}, status_code=503)
            await response(scope, receive, send)


@dataclass
class JarvisApplication:
    settings: Settings
    runtime: JarvisRuntime
    mcp: MCPServer
    app: Any

    async def start(self) -> None:
        await self.runtime.start()

    async def stop(self) -> None:
        await self.runtime.stop()


def _transport_security(settings: Settings) -> TransportSecuritySettings:
    parsed = urlsplit(settings.public_base_url)
    public_host = parsed.netloc
    public_hostname = parsed.hostname or ""
    allowed_hosts = {
        "127.0.0.1:*",
        "127.0.0.1",
        "localhost:*",
        "localhost",
        public_host,
    }
    if parsed.port == 443 or (parsed.port is None and parsed.scheme == "https"):
        allowed_hosts.add(public_hostname)
        allowed_hosts.add(public_hostname + ":443")
    if parsed.port is None and parsed.scheme == "http":
        allowed_hosts.add(public_hostname)
    allowed_origins = {
        "http://127.0.0.1:*",
        "http://localhost:*",
        settings.public_origin,
    }
    if not settings.is_loopback_public:
        # Browsers may send an Origin for the public OAuth login page.
        allowed_origins.add(settings.public_origin)
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=sorted(allowed_hosts),
        allowed_origins=sorted(allowed_origins),
    )


def create_application(settings: Settings) -> JarvisApplication:
    runtime = JarvisRuntime(settings)
    panel = OwnerPanel(runtime)

    @asynccontextmanager
    async def lifespan(_server: MCPServer):
        await runtime.start()
        await panel.start()
        try:
            yield runtime
        finally:
            await panel.stop()
            await runtime.stop()

    auth_settings = build_auth_settings(settings) if settings.auth_mode == "oauth" else None
    mcp = MCPServer(
        name="jarvis-core",
        title="Jarvis Core",
        version=__version__,
        description="Local execution layer for allowed agents, with MCP Events and structured technical metrics.",
        instructions=INSTRUCTIONS,
        lifespan=lifespan,
        log_level=settings.log_level
        if settings.log_level in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
        else "INFO",
        auth=auth_settings,
        auth_server_provider=runtime.oauth_provider,
    )
    panel.register(mcp)
    register_tools(mcp, runtime)
    register_agent_tools(mcp, runtime)
    register_event_methods(mcp, runtime)
    register_update_confirm_route(mcp, runtime.self_update)
    if runtime.oauth_provider is not None:
        register_login_route(mcp, runtime.oauth_provider)

        @mcp.custom_route("/.well-known/oauth-protected-resource", methods=["GET"])
        async def protected_resource_root(_request):
            # RFC 9728 root fallback. The path-specific endpoint is emitted by
            # the SDK and advertised from WWW-Authenticate; this root document
            # helps clients that probe the well-known root directly.
            return JSONResponse(
                {
                    "resource": settings.public_mcp_url,
                    "authorization_servers": [settings.public_base_url.rstrip("/") + "/"],
                    "scopes_supported": list(ALLOWED_SCOPES),
                    "bearer_methods_supported": ["header"],
                    "resource_name": "Jarvis Core",
                },
                headers={
                    "Cache-Control": "public, max-age=3600",
                    "Access-Control-Allow-Origin": "*",
                },
            )

    base_app = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        json_response=True,
        stateless_http=False,
        max_request_body_size=settings.max_request_body_bytes,
        session_idle_timeout=300.0,
        max_sessions=settings.max_http_sessions,
        transport_security=_transport_security(settings),
        host=settings.host,
    )
    app = EventsCapabilityMiddleware(base_app, path="/mcp", max_request_body=settings.max_request_body_bytes)
    if auth_settings is not None:
        app = OAuthDiscoveryMiddleware(
            app,
            protected_resource_path="/.well-known/oauth-protected-resource/mcp",
            authorization_server_path="/.well-known/oauth-authorization-server",
            scopes=list(ALLOWED_SCOPES),
        )
        app = AuthorizationResponseIssuerMiddleware(
            app,
            path="/authorize",
            issuer=settings.public_base_url.rstrip("/") + "/",
        )
        app = OAuthMaintenanceFence(app, runtime)
    return JarvisApplication(settings=settings, runtime=runtime, mcp=mcp, app=app)
