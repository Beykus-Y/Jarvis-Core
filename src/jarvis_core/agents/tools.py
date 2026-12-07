"""MCP tools for the real executor control plane."""

from __future__ import annotations

import asyncio
from typing import Any, Literal

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations

from ..auth import READ_SCOPE, WRITE_SCOPE
from ..errors import (
    AgentTaskConflict,
    AgentTaskNotFound,
    AgentValidationError,
    ExecutorUnavailable,
    ProjectNotAllowed,
)
from ..maintenance import MaintenanceError, MaintenanceFenced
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


def register_agent_tools(mcp: MCPServer, runtime: JarvisRuntime) -> None:
    read_meta = _meta(runtime, [READ_SCOPE])
    write_meta = _meta(runtime, [READ_SCOPE, WRITE_SCOPE])
    service = runtime.agents

    @mcp.tool(
        title="List agent executors",
        description="List configured local executors, their availability, version, and capabilities. Read-only.",
        annotations=READ_ONLY,
        meta=read_meta,
    )
    async def list_agent_executors() -> dict[str, Any]:
        return service.list_executors()

    @mcp.tool(
        title="List allowed agent models",
        description=(
            "List exact provider/model identifiers allowed for the OpenCode executor. "
            "Provider and subscription limits are reported separately. Read-only."
        ),
        annotations=READ_ONLY,
        meta=read_meta,
    )
    async def list_agent_models(executor: str = "opencode") -> dict[str, Any]:
        try:
            return service.list_models(executor)
        except ExecutorUnavailable as exc:
            raise ToolError(str(exc)) from exc

    @mcp.tool(
        title="Sync an allowed project branch",
        description=(
            "Fetch one exact branch from the project's configured origin into its matching remote-tracking ref. "
            "The project working tree is not checked out or modified. Requires write scope."
        ),
        annotations=WRITE_SAFE,
        meta=write_meta,
    )
    async def sync_project(project: str, branch: str) -> dict[str, Any]:
        require_tool_scope(WRITE_SCOPE)
        try:
            return await asyncio.to_thread(service.sync_project, project=project, branch=branch)
        except (AgentValidationError, ProjectNotAllowed) as exc:
            raise ToolError(str(exc)) from exc
        except (MaintenanceFenced, MaintenanceError) as exc:
            raise ToolError("Project sync is fenced by maintenance") from exc

    @mcp.tool(
        title="Start a real agent task",
        description=(
            "Queue a real executor task in the independent supervisor. When remote_branch is supplied, "
            "perform a bounded fetch and SHA check before queueing. "
            "Only allowlisted projects and exact allowlisted models are accepted. The task runs "
            "in an isolated git worktree created from base_ref (default HEAD); expected_base_sha "
            "can require an exact commit match. Set remote_branch or use canonical "
            "base_ref=refs/remotes/origin/<branch> to fetch that exact origin branch before the SHA check; "
            "other explicit base_ref values remain local. For Antigravity, expected_result=worktree_changes requires "
            "an observable Git patch and response requires a final response. Default auto preserves legacy behavior. "
            "Large logs/results are retrieved separately. Write operation."
        ),
        annotations=WRITE_SAFE,
        meta=write_meta,
    )
    async def start_agent_task(
        project: str,
        model: str,
        prompt: str,
        executor: str = "opencode",
        reasoning: str | None = None,
        timeout_seconds: int | None = None,
        task_id: str | None = None,
        branch: str | None = None,
        worktree: str | None = None,
        base_ref: str | None = None,
        expected_base_sha: str | None = None,
        remote_branch: str | None = None,
        expected_result: Literal["auto", "response", "worktree_changes"] = "auto",
    ) -> dict[str, Any]:
        require_tool_scope(WRITE_SCOPE)
        try:
            return await asyncio.to_thread(
                service.start,
                project=project,
                executor=executor,
                model=model,
                prompt=prompt,
                reasoning=reasoning,
                timeout_seconds=timeout_seconds,
                task_id=task_id,
                branch=branch,
                worktree=worktree,
                base_ref=base_ref,
                expected_base_sha=expected_base_sha,
                remote_branch=remote_branch,
                expected_result=expected_result,
            )
        except (AgentValidationError, AgentTaskConflict, ExecutorUnavailable, ProjectNotAllowed) as exc:
            raise ToolError(str(exc)) from exc
        except (MaintenanceFenced, MaintenanceError) as exc:
            raise ToolError("Task admission is fenced by maintenance") from exc

    @mcp.tool(
        title="Get agent task status",
        description="Return status, heartbeat, stable IDs, stop reason, and technical metrics for a task. Read-only.",
        annotations=READ_ONLY,
        meta=read_meta,
    )
    async def get_agent_task_status(task_id: str) -> dict[str, Any]:
        try:
            return service.status(task_id)
        except (AgentValidationError, AgentTaskNotFound) as exc:
            raise ToolError(str(exc)) from exc

    @mcp.tool(
        title="Get agent task result",
        description=(
            "Return the task result summary, artifact inventory, session ID, and metrics. "
            "Full logs are requested with get_agent_task_log. Read-only."
        ),
        annotations=READ_ONLY,
        meta=read_meta,
    )
    async def get_agent_task_result(task_id: str, max_chars: int = 12000) -> dict[str, Any]:
        try:
            return service.result(task_id, max_chars=max_chars)
        except (AgentValidationError, AgentTaskNotFound) as exc:
            raise ToolError(str(exc)) from exc

    @mcp.tool(
        title="Get agent task log chunk",
        description="Read a bounded chunk of stdout or stderr for a task. Read-only.",
        annotations=READ_ONLY,
        meta=read_meta,
    )
    async def get_agent_task_log(
        task_id: str,
        stream: str = "stdout",
        offset: int = 0,
        limit: int = 16384,
    ) -> dict[str, Any]:
        try:
            return service.log(task_id, stream=stream, offset=offset, limit=limit)
        except (AgentValidationError, AgentTaskNotFound) as exc:
            raise ToolError(str(exc)) from exc

    @mcp.tool(
        title="Cancel agent task",
        description="Request cancellation. The supervisor terminates the whole process tree. Write operation.",
        annotations=WRITE_SAFE,
        meta=write_meta,
    )
    async def cancel_agent_task(task_id: str) -> dict[str, Any]:
        require_tool_scope(WRITE_SCOPE)
        try:
            return await asyncio.to_thread(service.cancel, task_id)
        except (AgentValidationError, AgentTaskNotFound) as exc:
            raise ToolError(str(exc)) from exc
        except (MaintenanceFenced, MaintenanceError) as exc:
            raise ToolError("Task writes are fenced by maintenance") from exc

    @mcp.tool(
        title="List active agent tasks",
        description="List queued, starting, and running real executor tasks. Read-only.",
        annotations=READ_ONLY,
        meta=read_meta,
    )
    async def list_active_agent_tasks() -> dict[str, Any]:
        return service.active()

    @mcp.tool(
        title="Get agent execution limits",
        description=(
            "Return shared CPU/RAM/concurrency limits, timeout bounds, allowed projects/models, "
            "and per-provider status. Provider quotas are never merged. Read-only."
        ),
        annotations=READ_ONLY,
        meta=read_meta,
    )
    async def get_agent_limits() -> dict[str, Any]:
        return await service.limits_for_mcp()

    @mcp.tool(
        title="Preflight agent request",
        description=(
            "Read-only readiness snapshot for an allowed project and exact provider/model. "
            "Separates configured, observed, verified, and unknown evidence; no task is started."
        ),
        annotations=READ_ONLY,
        meta=read_meta,
    )
    async def get_agent_preflight(project: str, model: str, executor: str = "opencode") -> dict[str, Any]:
        return service.preflight(project=project, model=model, executor=executor)
