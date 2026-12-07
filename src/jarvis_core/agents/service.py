"""MCP-facing control plane for real agent tasks."""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import uuid
from pathlib import Path
from typing import Any

from ..config import Settings
from ..db import Database
from ..errors import (
    AgentTaskConflict,
    AgentValidationError,
    ExecutorUnavailable,
    ProjectNotAllowed,
)
from ..events import EventService
from ..maintenance import MaintenanceFenced, MaintenanceGate
from ..timeutil import parse_iso, utcnow
from . import antigravity
from .git_sync import project_sync_lock, validate_remote_branch
from .git_sync_ipc import request_sync
from .opencode import OpenCodeAdapter
from .publisher import AgentEventPublisher
from .quota import normalize_snapshot, snapshot_from_limits
from .readiness import freshness, resource_evidence
from .repository import AgentRepository
from .util import (
    PROVIDER_SUBSCRIPTIONS,
    allowed_spool_uids,
    provider_for_model,
    request_fingerprint,
    resolve_project,
    secure_list_files,
    secure_read_json,
    secure_read_slice,
    secure_read_tail,
    subscription_for_model,
    validate_branch,
    validate_task_id,
    validate_variant,
)
from .worker_process_readiness import SNAPSHOT, process_view
from .worker_usage import (
    WORKER_USAGE_FILENAME,
    WORKER_USAGE_MAX_BYTES,
    normalize_worker_shared_usage,
    unknown_worker_shared_usage,
)


class AgentControlService:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        events: EventService,
        maintenance: MaintenanceGate | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.events = events
        self.maintenance = maintenance or MaintenanceGate(settings.data_dir / "maintenance.sqlite3")
        self.repository = AgentRepository(db)
        self.publisher = AgentEventPublisher(db, events, self.repository)
        self.adapter = OpenCodeAdapter(settings)
        self._artifact_uids = allowed_spool_uids(settings.executor_user)

    # ------------------------------------------------------------------ catalog

    async def limits_for_mcp(self) -> dict[str, Any]:
        """During health-only multi-slot startup, wait briefly for worker evidence."""
        report = await asyncio.to_thread(self.limits)
        if self.settings.agent_max_concurrency <= 1:
            return report
        maintenance = await asyncio.to_thread(self.maintenance.status)
        if maintenance.get("mode") != "health_only":
            return report

        loop = asyncio.get_running_loop()
        # The legacy updater's one-shot MCP request has a 15-second client
        # timeout; leave 3 seconds for request handling and response delivery.
        deadline = loop.time() + 12.0
        while True:
            worker = report.get("worker_runtime")
            if not isinstance(worker, dict) or worker.get("status") not in {"unknown", "stale"}:
                return report
            remaining = deadline - loop.time()
            if remaining <= 0:
                return report
            await asyncio.sleep(min(0.25, remaining))
            report = await asyncio.to_thread(self.limits)

    def list_executors(self) -> dict[str, Any]:
        states = self.repository.get_executor_states()
        state = states.get("opencode", {})
        checked = state.get("checked_at")
        health = freshness(checked, self.settings.agent_stale_after_seconds)
        stale = health["status"] != "fresh"
        worker_isolated = self.settings.worker_isolated
        result = {
            "executors": [
                {
                    "name": "opencode",
                    "kind": "local-cli",
                    "available": None if worker_isolated else bool(state.get("available")) and not stale,
                    "availability_status": "unknown" if worker_isolated else ("stale" if stale else "observed"),
                    "observation_source": "control_process",
                    "worker_probe": "not_available" if worker_isolated else "same_process",
                    "freshness": health,
                    "version": state.get("version"),
                    "checked_at": checked,
                    "supervisor_running": not stale,
                    "isolation": self._isolation(),
                    "capabilities": self.adapter.describe(),
                }
            ],
        }

        if self.settings.antigravity_binary:
            models, catalog_health, catalog_version = self._antigravity_catalog()
            result["executors"].append(
                {
                    "name": antigravity.EXECUTOR,
                    "kind": "local-cli",
                    "available": None,
                    "availability_status": "unknown",
                    "observation_source": "isolated_worker_catalog" if models is not None else "configured",
                    "worker_probe": catalog_health["status"],
                    "freshness": catalog_health,
                    "version": catalog_version,
                    "checked_at": catalog_health["checked_at"],
                    "supervisor_running": not stale,
                    "isolation": self._isolation(),
                    "capabilities": {"quota_source": "antigravity_cli_usage", "shell_permission_bypass": False},
                }
            )
        return result

    def _antigravity_catalog(self) -> tuple[list[str] | None, dict[str, Any], str | None]:
        root = self.settings.worker_root
        if root is None:
            return None, freshness(None, 600), None
        snapshot = secure_read_json(
            root,
            root / antigravity.CATALOG_FILENAME,
            allowed_uids=self._artifact_uids,
            max_bytes=64 * 1024,
        )
        checked = snapshot.get("checked_at") if snapshot else None
        health = freshness(checked if isinstance(checked, str) else None, 600)
        models = snapshot.get("models") if snapshot else None
        version = snapshot.get("version") if snapshot else None
        version = version if isinstance(version, str) and re.fullmatch(r"[0-9][a-zA-Z0-9+.-]{0,40}", version) else None
        if health["status"] != "fresh" or not isinstance(models, list):
            return None, health, version
        return (
            [model for model in models if isinstance(model, str) and antigravity.SLUG_RE.fullmatch(model)],
            health,
            version,
        )

    def runtime_info(self) -> dict[str, Any]:
        """Safe advertised runtime details without host paths or account names."""
        executors = self.list_executors()["executors"]
        return {
            "project_sync": {
                "tool": "sync_project",
                "supported": True,
                "transport": "supervisor_unix_socket",
                "timeout_seconds": 75,
            },
            "executors": [
                {
                    key: entry[key]
                    for key in (
                        "name",
                        "kind",
                        "available",
                        "availability_status",
                        "observation_source",
                        "worker_probe",
                        "freshness",
                        "version",
                    )
                    if key in entry
                }
                for entry in executors
            ],
        }

    def list_models(self, executor: str = "opencode") -> dict[str, Any]:
        if executor == antigravity.EXECUTOR and self.settings.antigravity_binary:
            catalog, health, _ = self._antigravity_catalog()
            models = []
            for model in self.settings.antigravity_allowed_models:
                observed = model.split("/", 1)[1] in catalog if catalog is not None else None
                models.append(
                    {
                        "id": model,
                        "provider": antigravity.EXECUTOR,
                        "subscription": None,
                        "executor": antigravity.EXECUTOR,
                        "reasoning_parameter": "catalog_model_slug",
                        "cli_available": observed,
                        "cli_availability": {
                            "status": "unknown" if observed is None else ("available" if observed else "unavailable"),
                            "source": "isolated_worker_catalog" if observed is not None else "not_observed",
                            "checked_at": health["checked_at"],
                        },
                    }
                )
            return {
                "executor": antigravity.EXECUTOR,
                "models": models,
                "observed_catalog_slugs": catalog,
                "cli_models_checked_at": health["checked_at"],
            }
        if executor != "opencode":
            raise ExecutorUnavailable(f"Unknown executor: {executor}")
        states = self.repository.get_executor_states()
        state = states.get("opencode", {})
        details = state.get("details") or {}
        cli_models = details.get("available_models")
        worker_isolated = self.settings.worker_isolated
        models = []
        for model in self.settings.opencode_allowed_models:
            models.append(
                {
                    "id": model,
                    "provider": provider_for_model(model),
                    "subscription": subscription_for_model(model),
                    "executor": "opencode",
                    "reasoning_parameter": "opencode_model_variant",
                    "cli_available": (model in cli_models)
                    if isinstance(cli_models, list) and not worker_isolated
                    else None,
                    "cli_availability": {
                        "status": "unknown"
                        if worker_isolated or not isinstance(cli_models, list)
                        else ("available" if model in cli_models else "unavailable"),
                        "source": "worker_not_probed" if worker_isolated else "control_process",
                        "checked_at": state.get("checked_at") if isinstance(cli_models, list) else None,
                    },
                }
            )
        return {
            "executor": "opencode",
            "models": models,
            "cli_models_checked_at": state.get("checked_at") if isinstance(cli_models, list) else None,
        }

    def limits(self) -> dict[str, Any]:
        states = self.repository.get_executor_states()
        checked = states.get("opencode", {}).get("checked_at")
        freshness_info = freshness(checked, self.settings.agent_stale_after_seconds)
        stale = freshness_info["status"] != "fresh"
        providers: dict[str, dict[str, Any]] = {}
        for model in self.settings.opencode_allowed_models + self.settings.antigravity_allowed_models:
            provider = provider_for_model(model)
            entry = providers.setdefault(
                provider,
                {
                    "provider": provider,
                    "subscription": PROVIDER_SUBSCRIPTIONS.get(provider),
                    "models": [],
                    "limit_status": "unknown",
                    "limits_before": None,
                    "limits_after": None,
                    "reset_at": None,
                },
            )
            entry["models"].append(model)
        latest_limits = self._latest_provider_limits()
        for provider, entry in providers.items():
            latest = latest_limits.get(provider)
            entry["latest_observed"] = latest["limits"] if latest is not None else None
            entry["latest_quota"] = latest["normalized"] if latest is not None else None
            entry["evidence"] = "observed" if latest is not None else "unknown"
            entry["measured_at"] = latest["measured_at"] if latest is not None else None
            entry["source"] = latest["source"] if latest is not None else None
            entry["freshness"] = (
                freshness(entry["measured_at"], self.settings.agent_stale_after_seconds)["status"]
                if entry["measured_at"] is not None
                else "unknown"
            )
            entry["verified_billing"] = False
            entry["reset_at"] = None
        projects = self._project_names()
        active = len(self.repository.list_active())
        worker_runtime = self._worker_runtime_limits(has_active_tasks=bool(active))
        worker_shared_usage = worker_runtime.get("worker_shared_usage") or unknown_worker_shared_usage()
        return {
            "resource_limits": {
                "cpu_limit": self.settings.agent_cpu_limit,
                "memory_limit_mb": self.settings.agent_memory_limit_mb,
                "max_concurrency": self.settings.agent_max_concurrency,
                "control": {
                    "cpu_limit": self.settings.agent_cpu_limit,
                    "memory_limit_mb": self.settings.agent_memory_limit_mb,
                    "max_concurrency": self.settings.agent_max_concurrency,
                    "evidence": "configured",
                    "scope": "control_and_supervisor_processes",
                },
                "worker": worker_runtime,
                "scope": "configured_shared_budget",
                "verification": "declared_not_measured",
                "worker_shared_usage": worker_shared_usage,
                "enforcement": [
                    "systemd MemoryMax/CPUQuota for supervisor unit",
                    "CPU affinity for child tree",
                    "RSS supervisor monitor",
                ],
            },
            "timeouts": {
                "default_seconds": self.settings.agent_default_timeout_seconds,
                "min_seconds": self.settings.agent_min_timeout_seconds,
                "max_seconds": self.settings.agent_max_timeout_seconds,
            },
            "active_tasks": active,
            "worker_runtime": worker_runtime,
            "available_slots": max(0, self.settings.agent_max_concurrency - active),
            "supervisor_running": not stale,
            "executor_freshness": freshness_info,
            "executor_available": (
                None
                if self.settings.worker_isolated
                else bool(states.get("opencode", {}).get("available")) and not stale
            ),
            "providers": list(providers.values()),
            "projects": projects,
            "models": list(self.settings.opencode_allowed_models),
            "isolation": self._isolation(),
        }

    def _worker_runtime_limits(self, *, has_active_tasks: bool = False) -> dict[str, Any]:
        root = self.settings.worker_root
        unknown_usage = unknown_worker_shared_usage()
        if root is None:
            return {
                "status": "not_isolated",
                "evidence": "unknown",
                "measured_at": None,
                "worker_shared_usage": unknown_usage,
            }
        identity = secure_read_json(
            root,
            root / "worker-identity.json",
            allowed_uids=self._artifact_uids,
            max_bytes=WORKER_USAGE_MAX_BYTES,
        )
        required = {
            "worker_epoch",
            "pid",
            "heartbeat_at",
            "max_concurrency",
            "cpu_limit",
            "memory_limit_mb",
        }
        optional_usage = {"worker_shared_usage", "shared_usage"}
        identity_keys = set(identity) if identity is not None else set()
        if (
            identity is None
            or not required.issubset(identity_keys)
            or not identity_keys.issubset(required | optional_usage)
        ):
            return {
                "status": "unknown",
                "evidence": "unknown",
                "measured_at": None,
                "worker_shared_usage": unknown_usage,
            }
        if (
            type(identity["pid"]) is not int
            or identity["pid"] <= 0
            or not isinstance(identity["worker_epoch"], str)
            or not identity["worker_epoch"].startswith("epoch_")
            or len(identity["worker_epoch"]) < 32
        ):
            return {
                "status": "unknown",
                "evidence": "unknown",
                "measured_at": None,
                "worker_shared_usage": unknown_usage,
            }
        try:
            os.kill(identity["pid"], 0)
        except PermissionError:
            pass
        except OSError:
            return {
                "status": "stale",
                "evidence": "reported_worker_not_running",
                "measured_at": identity["heartbeat_at"],
                "worker_shared_usage": self._worker_shared_usage(root, identity, worker_running=False),
            }
        try:
            age = (utcnow() - parse_iso(identity["heartbeat_at"])).total_seconds()
        except (KeyError, TypeError, ValueError, OverflowError):
            return {
                "status": "unknown",
                "evidence": "unknown",
                "measured_at": None,
                "worker_shared_usage": unknown_usage,
            }
        if any(
            type(identity[field]) is not int or identity[field] < 1
            for field in ("max_concurrency", "cpu_limit", "memory_limit_mb")
        ):
            return {
                "status": "unknown",
                "evidence": "unknown",
                "measured_at": None,
                "worker_shared_usage": unknown_usage,
            }
        heartbeat_stale = age < -5 or age > self.settings.worker_heartbeat_stale_seconds
        usage = self._worker_shared_usage(
            root,
            identity,
            force_stale=heartbeat_stale,
        )
        if heartbeat_stale:
            return {
                "status": "stale",
                "evidence": "reported_stale",
                "measured_at": identity["heartbeat_at"],
                "worker_shared_usage": usage,
            }
        if identity["max_concurrency"] != self.settings.agent_max_concurrency:
            return {
                "status": "mismatch",
                "evidence": "worker_reported_configuration",
                "measured_at": identity["heartbeat_at"],
                "max_concurrency": identity["max_concurrency"],
                "worker_shared_usage": usage,
            }
        idle_processes = (
            {**process_view(None, None, 0), "reason": "active_task"}
            if has_active_tasks
            else process_view(
                secure_read_json(root, root / SNAPSHOT, allowed_uids=self._artifact_uids, max_bytes=1024),
                identity,
                self.settings.worker_heartbeat_stale_seconds,
            )
        )
        return {
            "status": "ready",
            "evidence": "worker_reported_configuration",
            "measured_at": identity["heartbeat_at"],
            "max_concurrency": identity["max_concurrency"],
            "cpu_limit": identity["cpu_limit"],
            "memory_limit_mb": identity["memory_limit_mb"],
            "worker_shared_usage": usage,
            "idle_service_processes": idle_processes,
        }

    def _worker_shared_usage(
        self,
        root: Path,
        identity: dict[str, Any],
        *,
        worker_running: bool = True,
        force_stale: bool = False,
    ) -> dict[str, Any]:
        snapshot = secure_read_json(
            root,
            root / WORKER_USAGE_FILENAME,
            allowed_uids=self._artifact_uids,
            max_bytes=WORKER_USAGE_MAX_BYTES,
        )
        if snapshot is None:
            # Compatibility for a worker that carries the same validated
            # document inside its identity heartbeat instead of the sibling file.
            snapshot = identity.get("worker_shared_usage", identity.get("shared_usage"))
        return normalize_worker_shared_usage(
            snapshot,
            worker_epoch=identity.get("worker_epoch"),
            worker_pid=identity.get("pid"),
            stale_after_seconds=self.settings.worker_heartbeat_stale_seconds,
            worker_running=worker_running,
            force_stale=force_stale,
        )

    def preflight(self, *, project: str, model: str, executor: str = "opencode") -> dict[str, Any]:
        """Aggregate read-only readiness evidence for one project/model request."""
        now = utcnow().isoformat().replace("+00:00", "Z")
        executor_state = self.repository.get_executor_states().get(executor, {})
        checked = executor_state.get("checked_at")
        health = freshness(checked, self.settings.agent_stale_after_seconds)
        details = executor_state.get("details") or {}
        models = details.get("available_models")
        is_agy = executor == antigravity.EXECUTOR and bool(self.settings.antigravity_binary)
        allowed = (
            model in self.settings.antigravity_allowed_models
            if is_agy
            else (executor == "opencode" and model in self.settings.opencode_allowed_models)
        )
        worker_isolated = self.settings.worker_isolated
        routed = (model in models) if isinstance(models, list) and not worker_isolated else None
        catalog_health = None
        catalog_version = None
        if is_agy:
            models, catalog_health, catalog_version = self._antigravity_catalog()
            routed = model.removeprefix("antigravity/") in models if models is not None else None

        try:
            project_path = resolve_project(self.settings, project)
            project_ok: bool | None = project_path.is_dir()
        except (AgentValidationError, ProjectNotAllowed, OSError, ValueError):
            project_path, project_ok = None, False
        running = (
            (bool(executor_state.get("available")) and health["status"] == "fresh") if not worker_isolated else None
        )
        active = len(self.repository.list_active())
        provider_name = provider_for_model(model)
        subscription = subscription_for_model(model)
        supervisor_dead = health["status"] == "stale" or (
            not worker_isolated and health["status"] == "fresh" and not executor_state.get("available")
        )
        known_not_ready = (
            not project_ok
            or not allowed
            or self.settings.agent_max_concurrency <= active
            or supervisor_dead
            or (is_agy and routed is False)
            or (not worker_isolated and (running is False or routed is False))
        )
        readiness_status = (
            "not_ready"
            if known_not_ready
            else (
                "unknown"
                if worker_isolated or health["status"] == "unknown" or running is None or routed is None
                else "ready"
            )
        )
        observed_resources = resource_evidence(project_path)
        worker_runtime = self._worker_runtime_limits(has_active_tasks=bool(active))
        worker_shared_usage = worker_runtime.get("worker_shared_usage") or unknown_worker_shared_usage()
        return {
            "measured_at": now,
            "request": {"project": project, "model": model, "executor": executor},
            "readiness": readiness_status,
            "executor": {
                "available": running if not worker_isolated and health["status"] != "unknown" else None,
                "declared": executor == "opencode" or is_agy,
                "health": catalog_health if is_agy else health,
                "observation_source": "isolated_worker_catalog" if is_agy else "control_process",
                "worker_probe": catalog_health["status"]
                if catalog_health
                else ("not_available" if worker_isolated else "same_process"),
                "version": catalog_version if is_agy else executor_state.get("version"),
                "runtime_kind": "isolated_worker" if worker_isolated else "local_cli",
            },
            "project": {
                "allowed": project_ok,
                "configured": project in self._project_names(),
            },
            "model": {
                "allowed": allowed,
                "catalog_available": routed,
                "status": "unknown" if routed is None else ("available" if routed else "unavailable"),
                "scope": "worker" if worker_isolated else "control_process_cli_catalog",
                "catalog_source": ("isolated_worker_catalog" if routed is not None else "not_observed")
                if is_agy
                else ("worker_not_probed" if worker_isolated else "control_process"),
            },
            "slot": {
                "active": active,
                "configured_limit": self.settings.agent_max_concurrency,
                "available": max(0, self.settings.agent_max_concurrency - active),
            },
            "resources": {
                "declared": {
                    "cpu_limit": self.settings.agent_cpu_limit,
                    "memory_limit_mb": self.settings.agent_memory_limit_mb,
                },
                "observed_control_process": observed_resources,
                "idle_service_processes": worker_runtime.get("idle_service_processes", process_view(None, None, 0)),
                "worker_shared_budget": worker_shared_usage,
                "worker_shared_usage": worker_shared_usage,
            },
            "quota": {
                "provider": provider_name,
                "subscription": subscription,
                "scope": "provider_subscription",
                "evidence": "unknown",
                "verified_billing": False,
                "status": "unknown",
                "measured_at": None,
                "reset_at": None,
                "freshness": "unknown",
            },
            "billing": {"status": "unverified", "cli_cost_usd_is_confirmed_charge": False},
        }

    # ------------------------------------------------------------------- tasks

    def _existing_task_response(
        self,
        task_id: str,
        fingerprint: str,
        legacy_fingerprint: str,
        *,
        allow_legacy_retry: bool,
    ) -> dict[str, Any] | None:
        existing = self.repository.get_if_exists(task_id)
        if existing is None:
            return None
        is_legacy_retry = allow_legacy_retry and existing["request_hash"] == legacy_fingerprint
        if existing["request_hash"] != fingerprint and not is_legacy_retry:
            raise AgentTaskConflict(f"Task ID already exists with different input: {task_id}")
        view = self._view(existing)
        view["idempotent"] = True
        view["created"] = False
        return view

    def start(
        self,
        *,
        project: str,
        executor: str = "opencode",
        model: str,
        prompt: str,
        reasoning: str | None = None,
        timeout_seconds: int | None = None,
        task_id: str | None = None,
        branch: str | None = None,
        worktree: str | None = None,
        base_ref: str | None = None,
        expected_base_sha: str | None = None,
        remote_branch: str | None = None,
        expected_result: str = "auto",
    ) -> dict[str, Any]:
        if executor == antigravity.EXECUTOR and self.settings.antigravity_binary:
            if model not in self.settings.antigravity_allowed_models:
                raise AgentValidationError("model is not in JARVIS_AGY_ALLOWED_MODELS")
            if reasoning and (reasoning not in antigravity.EFFORTS or model.rsplit("-", 1)[-1] != reasoning):
                raise AgentValidationError("select an exact Antigravity catalog slug with the requested effort")
        elif executor != "opencode":
            raise ExecutorUnavailable(f"Unknown or disabled executor: {executor}")
        elif model not in self.settings.opencode_allowed_models:
            raise AgentValidationError("model is not in JARVIS_OPENCODE_ALLOWED_MODELS")
        if expected_result not in antigravity.EXPECTED_RESULTS or (
            expected_result != "auto" and executor != antigravity.EXECUTOR
        ):
            raise AgentValidationError("expected_result must be auto, or response/worktree_changes for Antigravity")
        if executor == antigravity.EXECUTOR and self.settings.antigravity_pool_size and not expected_base_sha:
            raise AgentValidationError("Antigravity pool requires the explicit full expected_base_sha")
        if not prompt or not prompt.strip():
            raise AgentValidationError("prompt must not be empty")
        if len(prompt.encode("utf-8")) > 64 * 1024:
            raise AgentValidationError("prompt exceeds 64 KiB")
        timeout = timeout_seconds if timeout_seconds is not None else self.settings.agent_default_timeout_seconds
        if not self.settings.agent_min_timeout_seconds <= timeout <= self.settings.agent_max_timeout_seconds:
            raise AgentValidationError("timeout_seconds is outside the configured range")
        if reasoning:
            reasoning = validate_variant(reasoning)
        if branch:
            branch = validate_branch(branch)
        if worktree and (not worktree.replace("-", "").replace("_", "").isalnum() or len(worktree) > 64):
            raise AgentValidationError("worktree label must be alphanumeric, '-' or '_' and <=64 chars")
        project_path = resolve_project(self.settings, project)
        task_id = validate_task_id(task_id) if task_id else "agent_" + uuid.uuid4().hex[:20]
        explicit_base_ref = base_ref is not None
        explicit_remote_branch = remote_branch is not None
        if base_ref is not None:
            base_ref = validate_branch(base_ref)
        if remote_branch is not None:
            remote_branch = validate_remote_branch(remote_branch)
            if base_ref is not None:
                raise AgentValidationError("provide either base_ref or remote_branch, not both")
        elif base_ref is not None and base_ref.startswith("refs/remotes/origin/"):
            remote_branch = validate_remote_branch(base_ref.removeprefix("refs/remotes/origin/"))
        base_ref = base_ref or "HEAD"
        if expected_base_sha is not None and not re.fullmatch(r"[0-9a-fA-F]{40,64}", expected_base_sha):
            raise AgentValidationError("expected_base_sha must be a full hexadecimal commit SHA")
        provider = provider_for_model(model)
        subscription = subscription_for_model(model)
        request_fields = {
            "project": project,
            "executor": executor,
            "model": model,
            "reasoning": reasoning,
            "prompt": prompt,
            "timeout_seconds": timeout,
            "branch": branch,
            "worktree": worktree,
            **({"expected_result": expected_result} if expected_result != "auto" else {}),
        }
        legacy_fingerprint = request_fingerprint(request_fields)
        fingerprint = request_fingerprint(
            {
                **request_fields,
                "base_ref": base_ref,
                "expected_base_sha": expected_base_sha.lower() if expected_base_sha else None,
                **({"remote_branch": remote_branch} if explicit_remote_branch else {}),
            }
        )
        allow_legacy_retry = not explicit_base_ref and not explicit_remote_branch and expected_base_sha is None
        existing_response = self._existing_task_response(
            task_id,
            fingerprint,
            legacy_fingerprint,
            allow_legacy_retry=allow_legacy_retry,
        )
        if existing_response is not None:
            return existing_response
        sync_evidence = None
        synced_sha = None
        if remote_branch is not None:
            if self.maintenance.status().get("mode") != "normal":
                raise MaintenanceFenced("project sync is fenced by maintenance")
            sync_evidence = request_sync(self.settings.data_dir, project, remote_branch)
            if sync_evidence["result"] != "synced":
                raise AgentValidationError(
                    "remote branch fetch was not confirmed: "
                    f"before_sha={sync_evidence['before_sha']} after_sha={sync_evidence['after_sha']} "
                    f"result={sync_evidence['result']} reason={sync_evidence['reason']}"
                )
            synced_sha = sync_evidence["after_sha"]
            if not isinstance(synced_sha, str) or not re.fullmatch(r"[0-9a-f]{40,64}", synced_sha):
                raise AgentValidationError("project sync supervisor returned an invalid commit SHA")
            base_ref = f"refs/remotes/origin/{remote_branch}"
        with (
            project_sync_lock(self.settings.data_dir / "agent-git-locks", project),
            self.maintenance.admission(),
        ):
            existing_response = self._existing_task_response(
                task_id,
                fingerprint,
                legacy_fingerprint,
                allow_legacy_retry=allow_legacy_retry,
            )
            if existing_response is not None:
                return existing_response
            if synced_sha is not None:
                base_sha = synced_sha
                try:
                    resolved = subprocess.run(
                        [
                            "git",
                            "-c",
                            f"safe.directory={project_path}",
                            "-C",
                            str(project_path),
                            "cat-file",
                            "-e",
                            f"{base_sha}^{{commit}}",
                        ],
                        cwd=project_path,
                        capture_output=True,
                        timeout=15,
                        check=False,
                    )
                except (OSError, subprocess.TimeoutExpired) as exc:
                    raise AgentValidationError("confirmed base commit is unavailable") from exc
                if resolved.returncode != 0:
                    raise AgentValidationError("confirmed base commit is unavailable")
            else:
                try:
                    resolved = subprocess.run(
                        [
                            "git",
                            "-c",
                            f"safe.directory={project_path}",
                            "-C",
                            str(project_path),
                            "rev-parse",
                            "--verify",
                            f"{base_ref}^{{commit}}",
                        ],
                        cwd=project_path,
                        capture_output=True,
                        text=True,
                        timeout=15,
                        check=False,
                    )
                except (OSError, subprocess.TimeoutExpired) as exc:
                    raise AgentValidationError("base ref could not be resolved") from exc
                if resolved.returncode != 0:
                    raise AgentValidationError(f"base ref does not resolve to a commit: {base_ref}")
                base_sha = resolved.stdout.strip().lower()
            if expected_base_sha and base_sha != expected_base_sha.lower():
                detail = f"base ref mismatch: {base_ref} resolved to {base_sha}, expected {expected_base_sha.lower()}"
                if sync_evidence is not None:
                    detail += (
                        "; fetch evidence: "
                        f"before_sha={sync_evidence['before_sha']} after_sha={sync_evidence['after_sha']} "
                        f"result={sync_evidence['result']} reason={sync_evidence['reason']}"
                    )
                raise AgentValidationError(detail)
            row, created = self.repository.create(
                task_id=task_id,
                run_id="run_" + uuid.uuid4().hex[:20],
                request_hash=fingerprint,
                project=project,
                project_path=str(project_path),
                executor=executor,
                provider=provider,
                model=model,
                reasoning=reasoning,
                subscription=subscription,
                prompt=prompt,
                timeout_seconds=timeout,
                branch=branch,
                worktree=worktree,
                base_ref=base_ref,
                base_sha=base_sha,
                expected_result=expected_result if expected_result != "auto" else None,
            )
        view = self._view(row)
        view["idempotent"] = not created
        view["created"] = created
        if sync_evidence is not None:
            view["git_sync"] = sync_evidence
        return view

    def sync_project(self, *, project: str, branch: str) -> dict[str, Any]:
        resolve_project(self.settings, project)
        branch = validate_remote_branch(branch)
        if self.maintenance.status().get("mode") != "normal":
            raise MaintenanceFenced("project sync is fenced by maintenance")
        result = request_sync(self.settings.data_dir, project, branch)
        return {"project": project, "branch": branch, **result}

    def status(self, task_id: str) -> dict[str, Any]:
        row = self.repository.get(task_id)
        view = self._view(row)
        heartbeat = row.get("heartbeat_at")
        if heartbeat:
            view["heartbeat_age_seconds"] = round((utcnow() - parse_iso(heartbeat)).total_seconds(), 3)
        else:
            view["heartbeat_age_seconds"] = None
        return view

    def active(self) -> dict[str, Any]:
        return {"tasks": [self._view(row) for row in self.repository.list_active()]}

    def result(self, task_id: str, *, max_chars: int = 12000) -> dict[str, Any]:
        row = self.repository.get(task_id)
        view = self._view(row)
        max_chars = max(256, min(max_chars, 64 * 1024))
        summary = row.get("result_summary") or ""
        root = self.settings.resolved_artifacts_root
        if not summary and row.get("stdout_path") and row.get("executor") != antigravity.EXECUTOR:
            summary = secure_read_tail(
                root,
                Path(row["stdout_path"]),
                max_chars,
                allowed_uids=self._artifact_uids,
            )
        artifacts: list[dict[str, Any]] = []
        if row.get("artifact_dir"):
            artifacts = secure_list_files(
                root,
                Path(row["artifact_dir"]),
                allowed_uids=self._artifact_uids,
            )
        return {
            **view,
            "result_available": bool(row["result_available"]),
            "result": summary[:max_chars] if summary else None,
            "artifacts": artifacts,
            "log_available": row.get("executor") != antigravity.EXECUTOR
            and bool(row.get("stdout_path") or row.get("stderr_path")),
            "session_export_available": bool(row.get("session_export_path")),
        }

    def log(
        self,
        task_id: str,
        *,
        stream: str = "stdout",
        offset: int = 0,
        limit: int = 16384,
    ) -> dict[str, Any]:
        row = self.repository.get(task_id)
        if stream not in {"stdout", "stderr"}:
            raise AgentValidationError("stream must be stdout or stderr")
        if row.get("executor") == antigravity.EXECUTOR:
            return {
                "task_id": task_id,
                "stream": stream,
                "text": "",
                "next_offset": 0,
                "has_more": False,
                "reason": "raw_antigravity_logs_local_only",
            }
        path_value = row.get(f"{stream}_path")
        if not path_value:
            return {"task_id": task_id, "stream": stream, "text": "", "next_offset": 0, "has_more": False}
        root = self.settings.resolved_artifacts_root
        limit = max(1, min(limit, 64 * 1024))
        text, next_offset, has_more = secure_read_slice(
            root,
            Path(path_value),
            offset=max(0, offset),
            limit=limit,
            allowed_uids=self._artifact_uids,
        )
        return {
            "task_id": task_id,
            "stream": stream,
            "text": text,
            "next_offset": next_offset,
            "has_more": has_more,
        }

    def cancel(self, task_id: str) -> dict[str, Any]:
        with self.maintenance.admission():
            row = self.repository.request_cancel(task_id)
            if row["status"] == "cancelled" and not row["terminal_event_emitted"]:
                self.publisher.emit_terminal(row)
        return self._view(row)

    # ----------------------------------------------------------------- internals

    def _isolation(self) -> dict[str, Any]:
        return {
            "mode": "separate-worker" if self.settings.worker_isolated else "local-fallback",
            "executor_user": self.settings.executor_user,
            "worker_root": str(self.settings.worker_root) if self.settings.worker_root else None,
            "shared_budget": "jarvisworkers.slice",
            "control_data_dir": str(self.settings.data_dir),
        }

    def _latest_provider_limits(self) -> dict[str, dict[str, Any]]:
        rows = self.db.fetchall(
            "SELECT provider, subscription, metrics_json FROM agent_tasks WHERE metrics_json IS NOT NULL "
            "ORDER BY COALESCE(finished_at, created_at) DESC LIMIT 200"
        )
        result: dict[str, dict[str, Any]] = {}
        for row in rows:
            provider = row["provider"]
            if provider in result:
                continue
            try:
                metrics = json.loads(row["metrics_json"])
            except ValueError:
                continue
            if not isinstance(metrics, dict):
                continue
            # Select matching raw and normalized records from the same phase.
            # A worker can persist the before snapshot before raw metrics are available.
            for phase in ("after", "before"):
                limits = metrics.get(f"limits_{phase}")
                snapshot = metrics.get(f"quota_{phase}")
                normalized = normalize_snapshot(
                    snapshot,
                    provider=provider,
                    subscription=row["subscription"],
                )
                if limits or normalized["status"] == "observed":
                    break
            else:
                continue
            measured_at = normalized["measured_at"]
            if limits:
                # The raw Go envelope lets old observations use the same proven
                # semantics as new events without inventing timestamps.
                normalized = snapshot_from_limits(
                    limits,
                    provider=provider,
                    subscription=row["subscription"],
                    measured_at=measured_at,
                )
            result[provider] = {
                "limits": limits,
                "normalized": normalized,
                "measured_at": measured_at,
                "source": normalized["source"] if measured_at is not None else None,
            }
        return result

    def _project_names(self) -> list[str]:
        root = self.settings.resolved_projects_root
        if root is None or not root.exists():
            return []
        names = []
        try:
            for item in sorted(root.iterdir()):
                if item.is_dir() and not item.name.startswith("."):
                    names.append(item.name)
        except OSError:
            return []
        return names

    def _view(self, row: dict[str, Any]) -> dict[str, Any]:
        metrics = {}
        if row.get("metrics_json"):
            try:
                metrics = json.loads(row["metrics_json"])
            except ValueError:
                metrics = {}
        return {
            "task_id": row["id"],
            "run_id": row["run_id"],
            "project": row["project"],
            "executor": row["executor"],
            "provider": row["provider"],
            "subscription": row["subscription"],
            "model": row["model"],
            "reasoning": row["reasoning"],
            "branch": row.get("branch"),
            "base_ref": row.get("base_ref"),
            "base_sha": row.get("base_sha"),
            "worktree": row.get("worktree"),
            **({"expected_result": metrics.get("expected_result", "auto")} if row["executor"] == "antigravity" else {}),
            "status": row["status"],
            "created_at": row["created_at"],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "heartbeat_at": row.get("heartbeat_at"),
            "duration_ms": metrics.get("duration_ms"),
            "session_id": row["session_id"],
            "exit_code": row["exit_code"],
            "stop_reason": row["stop_reason"],
            "result_available": bool(row["result_available"]),
            "cancel_requested": bool(row["cancel_requested"]),
            "attempts": row["attempts"],
            "metrics": metrics,
            "error": row["error"],
        }
