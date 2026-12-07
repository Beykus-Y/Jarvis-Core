"""MCP tool and MCP Events method registration."""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from mcp import MCPError
from mcp.server import MCPServer
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import INVALID_PARAMS, ToolAnnotations
from mcp_types.version import HANDSHAKE_PROTOCOL_VERSIONS, MODERN_PROTOCOL_VERSIONS
from pydantic import StrictInt

from . import __version__
from .auth import MAINTENANCE_SCOPE, READ_SCOPE, WRITE_SCOPE
from .errors import (
    CallbackVerificationError,
    InvalidEventArguments,
    InvalidSubscriptionUrl,
    SubscriptionLimitReached,
    TaskNotFoundError,
)
from .installed_identity import get_installed_identity
from .maintenance import MaintenanceError, MaintenanceFenced
from .protocol import (
    EventsListParams,
    EventsSubscribeParams,
    EventsUnsubscribeParams,
)
from .runtime import JarvisRuntime
from .self_update import SelfUpdateError
from .timeutil import isoformat, parse_iso, utcnow
from .update_plan import prepare_update as build_update_plan

logger = logging.getLogger(__name__)

CALLBACK_ENDPOINT_ERROR = -32015
RESOURCE_EXHAUSTED = -32025
FORBIDDEN = -32024
WORKER_SLOT_TARGET_RE = re.compile(r"^(v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*))@slots=([123])$")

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


def current_principal() -> str:
    """Return the authenticated subject, or the local principal when auth is off."""

    token = get_access_token()
    if token is None:
        return "local"
    return token.subject or token.client_id


def require_tool_scope(scope: str) -> None:
    token = get_access_token()
    if token is not None and scope not in token.scopes:
        raise ToolError(f"Insufficient scope: {scope} is required")


def require_event_scope(scope: str) -> None:
    token = get_access_token()
    if token is not None and scope not in token.scopes:
        raise MCPError(FORBIDDEN, "Forbidden", {"required_scope": scope})


def require_explicit_maintenance_scope(auth_mode: str) -> None:
    """Maintenance changes require a separately granted OAuth capability."""
    token = get_access_token()
    if auth_mode != "oauth" or token is None or MAINTENANCE_SCOPE not in token.scopes:
        raise ToolError(f"Insufficient scope: {MAINTENANCE_SCOPE} is required")


def _tool_meta(auth_mode: str, scopes: list[str]) -> dict[str, Any]:
    if auth_mode == "oauth":
        return {"securitySchemes": [{"type": "oauth2", "scopes": scopes}]}
    return {"securitySchemes": [{"type": "noauth"}]}


def register_tools(mcp: MCPServer, runtime: JarvisRuntime) -> None:
    read_meta = _tool_meta(runtime.settings.auth_mode, [READ_SCOPE])
    write_meta = _tool_meta(runtime.settings.auth_mode, [READ_SCOPE, WRITE_SCOPE])
    maintenance_meta = _tool_meta(runtime.settings.auth_mode, [READ_SCOPE, MAINTENANCE_SCOPE])

    @mcp.tool(
        title="Ping Jarvis Core",
        description="Check that the local Jarvis Core MCP server is reachable. Read-only and side-effect free.",
        annotations=READ_ONLY,
        meta=read_meta,
    )
    async def ping() -> dict[str, Any]:
        """Return a simple availability response with the server time."""

        return {
            "status": "ok",
            "server": "jarvis-core",
            "version": __version__,
            "installed": get_installed_identity(),
            "server_time": isoformat(utcnow()),
        }

    @mcp.tool(
        title="Prepare Jarvis Core update",
        description=(
            "Return a read-only plan for the one source-pinned full commit SHA, separating verified, pending, "
            "and unknown evidence. Does not fetch, build, install, run commands, contact a deployment target, "
            "or apply an update."
        ),
        annotations=READ_ONLY,
        meta=read_meta,
    )
    async def prepare_update(commit: str) -> dict[str, Any]:
        """Describe update evidence without changing any state."""

        require_tool_scope(READ_SCOPE)
        return build_update_plan(commit)

    @mcp.tool(
        title="Get Jarvis Core server information",
        description=(
            "Return the server version, supported MCP protocol versions, advertised capabilities, "
            "and non-sensitive runtime counters. Read-only."
        ),
        annotations=READ_ONLY,
        meta=read_meta,
    )
    async def get_server_info() -> dict[str, Any]:
        """Describe the server and its current capabilities."""

        tool_names = [
            "ping",
            "get_server_info",
            "register_test_task",
            "get_task_status",
            "get_task_result",
            "get_task_event_delivery",
            "list_agent_executors",
            "list_agent_models",
            "sync_project",
            "start_agent_task",
            "get_agent_task_status",
            "get_agent_task_result",
            "get_agent_task_log",
            "cancel_agent_task",
            "list_active_agent_tasks",
            "get_agent_limits",
            "get_agent_preflight",
            "prepare_update",
            "check_core_updates",
            "request_core_update",
            "get_core_update_status",
            "get_maintenance_status",
        ]
        token = get_access_token()
        has_maintenance_scope = (
            runtime.settings.auth_mode == "oauth" and token is not None and MAINTENANCE_SCOPE in token.scopes
        )
        if has_maintenance_scope:
            tool_names.extend(["begin_maintenance", "resume_maintenance"])
        counts: dict[str, Any] = {}
        try:
            counts = runtime.counts()
        except Exception:  # noqa: BLE001 - status tool must remain available
            logger.warning("Runtime counters unavailable", exc_info=True)
        return {
            "name": "jarvis-core",
            "version": __version__,
            "installed": get_installed_identity(),
            "description": "Local execution layer for allowed agents, with MCP Events and structured technical metrics.",
            "protocol_versions": {
                "latest": MODERN_PROTOCOL_VERSIONS[-1],
                "modern": list(MODERN_PROTOCOL_VERSIONS),
                "legacy_handshake": list(HANDSHAKE_PROTOCOL_VERSIONS),
            },
            "capabilities": {
                "tools": tool_names,
                "events": {
                    "supported": True,
                    "delivery": ["webhook"],
                    "names": [event["name"] for event in runtime.events.catalog()],
                },
            },
            "execution": {
                "mode": "safe-simulation",
                "real_ai_models": False,
                "arbitrary_shell": False,
                "arbitrary_file_access": False,
                "executor_adapters": [
                    {
                        "name": runtime.tasks.executor.name,
                        "capabilities": runtime.tasks.executor.capabilities.as_dict(),
                        "simulation_only": True,
                    }
                ],
                "agent_runtime": runtime.agents.runtime_info() if runtime._db_open else {"status": "not_started"},
            },
            "security": {
                "bind": "127.0.0.1",
                "public_url": runtime.settings.public_mcp_url,
                "authorization": runtime.settings.auth_mode,
                "oauth_discovery": runtime.settings.auth_mode == "oauth",
                "required_read_scope": READ_SCOPE if runtime.settings.auth_mode == "oauth" else None,
                "write_scope": WRITE_SCOPE if runtime.settings.auth_mode == "oauth" else None,
                "maintenance_scope": MAINTENANCE_SCOPE if runtime.settings.auth_mode == "oauth" else None,
                "callback_https_required": not runtime.settings.allow_loopback_http_webhooks,
            },
            "uptime_seconds": round(runtime.uptime_seconds, 3),
            "counts": counts,
            "maintenance": await runtime.maintenance_status(),
        }

    @mcp.tool(
        title="Register a safe simulated test task",
        description=(
            "Register a safe simulated task that completes after a short delay and emits a "
            "task.completed MCP event. No AI model, shell, file, or network action is executed. "
            "Simulation only; real agents use start_agent_task."
        ),
        annotations=WRITE_SAFE,
        meta=write_meta,
    )
    async def register_test_task(delay_seconds: float = 2.0, label: str | None = None) -> dict[str, Any]:
        """Create a simulated task; completion is persisted and recoverable after restart."""

        require_tool_scope(WRITE_SCOPE)
        try:
            task = await runtime.tasks.register_test_task(delay_seconds=delay_seconds, label=label)
        except (MaintenanceFenced, MaintenanceError) as exc:
            raise ToolError("Task admission is fenced by maintenance") from exc
        except ValueError as exc:
            raise ToolError(str(exc)) from exc
        effective_delay = (parse_iso(task["complete_at"]) - parse_iso(task["created_at"])).total_seconds()
        return {
            **task,
            "effective_delay_seconds": round(effective_delay, 3),
            "hint": "Poll get_task_status; when completed, call get_task_result.",
        }

    @mcp.tool(
        title="Get simulated task status",
        description="Return the state and timestamps of a simulated Jarvis test task. Read-only.",
        annotations=READ_ONLY,
        meta=read_meta,
    )
    async def get_task_status(task_id: str) -> dict[str, Any]:
        """Return task status, completion timestamps, and event emission state."""

        try:
            return runtime.tasks.get_task(task_id)
        except TaskNotFoundError as exc:
            raise ToolError(f"Task not found: {task_id}") from exc

    @mcp.tool(
        title="Get simulated task result",
        description=(
            "Return the stored result of a completed simulated test task. If the task is still "
            "scheduled, available=false is returned with its current status. Read-only."
        ),
        annotations=READ_ONLY,
        meta=read_meta,
    )
    async def get_task_result(task_id: str) -> dict[str, Any]:
        """Return a task result only after completion; never executes anything."""

        try:
            return runtime.tasks.get_task_result(task_id)
        except TaskNotFoundError as exc:
            raise ToolError(f"Task not found: {task_id}") from exc

    @mcp.tool(
        title="Get terminal event delivery",
        description=(
            "Return the recorded terminal task event and delivery state for the caller's own "
            "webhook subscriptions. Shows status, attempt counts, state timestamps, and a bounded reason; "
            "never returns callback URLs, secrets, raw errors, or event payloads. Read-only."
        ),
        annotations=READ_ONLY,
        meta=read_meta,
    )
    async def get_task_event_delivery(task_id: str, run_id: str | None = None) -> dict[str, Any]:
        """Diagnose whether a terminal event was recorded and delivered."""

        require_tool_scope(READ_SCOPE)
        try:
            return runtime.events.terminal_delivery_report(
                task_id=task_id,
                run_id=run_id,
                principal=current_principal(),
            )
        except ValueError as exc:
            raise ToolError(str(exc)) from exc
        except Exception:  # noqa: BLE001 - diagnostics must fail closed without leaking details
            logger.exception("Terminal event delivery diagnostics failed")
            raise ToolError("Terminal event delivery diagnostics are unavailable") from None

    @mcp.tool(
        title="Check available Jarvis Core updates",
        description=(
            "Check published GitHub Releases for Beykus-Y/Jarvis-Core and return the latest "
            "verified Ubuntu 22.04 / Python 3.10 release bundle and SHA-256 without modifying state."
        ),
        annotations=READ_ONLY,
        meta=read_meta,
    )
    async def check_core_updates(target: str = "latest") -> dict[str, Any]:
        require_tool_scope(READ_SCOPE)
        try:
            return await asyncio.to_thread(runtime.self_update.check_updates, target)
        except SelfUpdateError as exc:
            raise ToolError(str(exc)) from None

    @mcp.tool(
        title="Request Jarvis Core self-update",
        description=(
            "Create a pending core update request for a published GitHub Release (default: latest) "
            "It may include worker_slots as an integer 1–3; owner confirmation binds this value, "
            "and the updater applies it only if restarted control and worker both report it. "
            "The tool returns an owner confirmation URL (/oauth/update-confirm). After the owner confirms "
            "with their password, the independent updater applies the update without SSH and emits "
            "an update.terminal webhook event."
        ),
        annotations=WRITE_SAFE,
        meta=write_meta,
    )
    async def request_core_update(target: str = "latest", worker_slots: StrictInt | None = None) -> dict[str, Any]:
        require_tool_scope(WRITE_SCOPE)
        try:
            if "@" in target:
                match = WORKER_SLOT_TARGET_RE.fullmatch(target)
                if match is None:
                    raise SelfUpdateError("Slot compatibility target must be vMAJOR.MINOR.PATCH@slots=1|2|3")
                if worker_slots is not None:
                    raise SelfUpdateError("Specify worker slots either in target or worker_slots, not both")
                target, worker_slots = match.group(1), int(match.group(2))
            async with runtime.maintenance.async_admission():
                return await asyncio.to_thread(runtime.self_update.create_update_request, target, worker_slots)
        except (MaintenanceFenced, MaintenanceError) as exc:
            raise ToolError("Update requests are fenced by maintenance") from exc
        except SelfUpdateError as exc:
            raise ToolError(str(exc)) from None

    @mcp.tool(
        title="Get Jarvis Core update status",
        description="Return pending, queued, or terminal auto-update outcomes.",
        annotations=READ_ONLY,
        meta=read_meta,
    )
    async def get_core_update_status(update_id: str | None = None) -> dict[str, Any]:
        require_tool_scope(READ_SCOPE)
        try:
            return await asyncio.to_thread(runtime.self_update.get_status, update_id)
        except SelfUpdateError as exc:
            raise ToolError(str(exc)) from None

    @mcp.tool(
        title="Get maintenance status",
        description="Return the read-only cross-process task admission and runtime fence state.",
        annotations=READ_ONLY,
        meta=read_meta,
    )
    async def get_maintenance_status() -> dict[str, Any]:
        require_tool_scope(READ_SCOPE)
        return await runtime.maintenance_status()

    if runtime.settings.auth_mode == "oauth":

        @mcp.tool(
            title="Begin maintenance drain (operator)",
            description=(
                "Fence new task and OAuth write admissions, allow accepted tasks to finish, and enter health-only "
                "mode only after active work reaches zero. Requires the explicit jarvis.maintenance scope. "
                "A timeout leaves the fence draining."
            ),
            annotations=WRITE_SAFE,
            meta=maintenance_meta,
        )
        async def begin_maintenance(timeout_seconds: float = 300.0) -> dict[str, Any]:
            require_explicit_maintenance_scope(runtime.settings.auth_mode)
            try:
                return await runtime.begin_maintenance(timeout_seconds)
            except Exception:  # do not leak local state paths or SQLite details
                logger.exception("Maintenance drain failed")
                raise ToolError("Maintenance drain failed closed; inspect maintenance status") from None

        @mcp.tool(
            title="Resume normal runtime (operator)",
            description="Requires the explicit jarvis.maintenance operator scope and matching generation.",
            annotations=WRITE_SAFE,
            meta=maintenance_meta,
        )
        async def resume_maintenance(generation: int) -> dict[str, Any]:
            require_explicit_maintenance_scope(runtime.settings.auth_mode)
            try:
                return await runtime.resume_maintenance(generation)
            except Exception:
                logger.exception("Maintenance resume failed")
                raise ToolError(
                    "Maintenance resume outcome is unknown; inspect maintenance status before recovery"
                ) from None


def register_event_methods(mcp: MCPServer, runtime: JarvisRuntime) -> None:
    """Register events/list, events/subscribe, events/unsubscribe as JSON-RPC methods."""

    lowlevel = mcp._lowlevel_server  # pinned to mcp==2.3.0; custom methods are a documented low-level API

    async def list_events(_ctx, _params: EventsListParams) -> dict[str, Any]:
        return {"events": runtime.events.catalog()}

    async def subscribe_events(_ctx, params: EventsSubscribeParams) -> dict[str, Any]:
        require_event_scope(WRITE_SCOPE)
        try:
            async with runtime.maintenance.async_admission():
                return await runtime.events.subscribe(
                    name=params.name,
                    arguments=params.arguments,
                    callback_url=params.delivery.url,
                    secret=params.delivery.secret,
                    ttl_ms=params.ttl_ms,
                    principal=current_principal(),
                )
        except (MaintenanceFenced, MaintenanceError) as exc:
            raise MCPError(FORBIDDEN, "Maintenance fence is closed") from exc
        except KeyError as exc:
            raise MCPError(INVALID_PARAMS, f"Unknown event: {params.name}") from exc
        except InvalidEventArguments as exc:
            raise MCPError(INVALID_PARAMS, f"Invalid subscription arguments: {exc}") from exc
        except InvalidSubscriptionUrl as exc:
            raise MCPError(INVALID_PARAMS, f"Invalid subscription: {exc.reason}") from exc
        except SubscriptionLimitReached as exc:
            raise MCPError(
                RESOURCE_EXHAUSTED,
                "Subscription limit reached",
                {"limit": "subscriptions", "max": exc.limit},
            ) from exc
        except CallbackVerificationError as exc:
            raise MCPError(
                CALLBACK_ENDPOINT_ERROR,
                "Callback endpoint verification failed",
                {"reason": exc.reason},
            ) from exc

    async def unsubscribe_events(_ctx, params: EventsUnsubscribeParams) -> dict[str, Any]:
        require_event_scope(WRITE_SCOPE)
        # Idempotent by contract: unknown or already-removed subscriptions return an empty result.
        try:
            async with runtime.maintenance.async_admission():
                return await runtime.events.unsubscribe(
                    name=params.name,
                    arguments=params.arguments,
                    callback_url=params.delivery.url,
                    principal=current_principal(),
                )
        except (MaintenanceFenced, MaintenanceError) as exc:
            raise MCPError(FORBIDDEN, "Maintenance fence is closed") from exc

    lowlevel.add_request_handler("events/list", EventsListParams, list_events)
    lowlevel.add_request_handler("events/subscribe", EventsSubscribeParams, subscribe_events)
    lowlevel.add_request_handler("events/unsubscribe", EventsUnsubscribeParams, unsubscribe_events)
