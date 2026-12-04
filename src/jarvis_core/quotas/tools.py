"""MCP tools for normalized quota status, refresh, history, and captures."""

from __future__ import annotations

from typing import Any

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations

from ..auth import READ_SCOPE, WRITE_SCOPE
from ..runtime import JarvisRuntime
from ..server import require_tool_scope

READ_ONLY = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)
WRITE_SAFE = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=False,
    open_world_hint=False,
)


def _meta(runtime: JarvisRuntime, scopes: list[str]) -> dict[str, Any]:
    if runtime.settings.auth_mode == "oauth":
        return {"securitySchemes": [{"type": "oauth2", "scopes": scopes}]}
    return {"securitySchemes": [{"type": "noauth"}]}


def register_quota_tools(mcp: MCPServer, runtime: JarvisRuntime) -> None:
    read_meta = _meta(runtime, [READ_SCOPE])
    write_meta = _meta(runtime, [READ_SCOPE, WRITE_SCOPE])
    service = runtime.quotas

    @mcp.tool(
        title="Get normalized provider quota status",
        description=(
            "Return cached or freshly collected Codex/OpenCode quota windows grouped by provider, "
            "subscription, opaque local scope, and bucket. Missing values are null/unknown, not zero. "
            "The call never starts a model. Read-only."
        ),
        annotations=READ_ONLY,
        meta=read_meta,
    )
    async def get_quota_status(
        provider: str | None = None,
        scope: str | None = None,
        bucket: str | None = None,
    ) -> dict[str, Any]:
        try:
            return await service.status(provider=provider, scope=scope, bucket=bucket)
        except ValueError as exc:
            raise ToolError(str(exc)) from exc

    @mcp.tool(
        title="Force a quota refresh",
        description=(
            "Bypass the cache and measure one provider/scope once. Concurrent calls for the same "
            "scope are single-flighted. This is a managed refresh, not a quota reset, and never "
            "starts a model or consumes reset credits. Write operation."
        ),
        annotations=WRITE_SAFE,
        meta=write_meta,
    )
    async def refresh_quota(
        provider: str,
        scope: str | None = None,
        bucket: str | None = None,
    ) -> dict[str, Any]:
        require_tool_scope(WRITE_SCOPE)
        try:
            return await service.status(provider=provider, scope=scope, bucket=bucket, force=True)
        except ValueError as exc:
            raise ToolError(str(exc)) from exc

    @mcp.tool(
        title="Get bounded quota history",
        description=(
            "Return normalized quota snapshots with cursor pagination. History is bounded per "
            "provider/scope/bucket and excludes credentials, raw provider payloads, account IDs, "
            "and workspace paths. Read-only."
        ),
        annotations=READ_ONLY,
        meta=read_meta,
    )
    async def get_quota_history(
        provider: str | None = None,
        scope: str | None = None,
        correlation_id: str | None = None,
        limit: int = 20,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        try:
            return await service.history(
                provider=provider,
                scope=scope,
                correlation_id=correlation_id,
                limit=limit,
                cursor=cursor,
            )
        except ValueError as exc:
            raise ToolError(str(exc)) from exc

    @mcp.tool(
        title="Capture a before/after quota snapshot",
        description=(
            "Measure one provider scope for an orchestrator correlation ID and phase (before/after). "
            "No Cloud lifecycle is managed and no model is started. After-captures return comparable "
            "scope deltas only when reset/scope/window data match; deltas are never attributed to a "
            "single agent. Write operation."
        ),
        annotations=WRITE_SAFE,
        meta=write_meta,
    )
    async def capture_quota_snapshot(
        correlation_id: str,
        phase: str,
        provider: str = "codex",
        scope: str | None = None,
        bucket: str | None = None,
    ) -> dict[str, Any]:
        require_tool_scope(WRITE_SCOPE)
        try:
            return await service.capture(
                correlation_id=correlation_id,
                phase=phase,
                provider=provider,
                scope=scope,
                bucket=bucket,
            )
        except ValueError as exc:
            raise ToolError(str(exc)) from exc
