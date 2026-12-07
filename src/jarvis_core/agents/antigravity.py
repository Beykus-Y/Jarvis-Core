"""Adapter for the documented Google Antigravity headless CLI, not an auth bridge."""

from __future__ import annotations

import json
import os
import re
import selectors
import signal
import subprocess
import time
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from os import getuid
from pathlib import Path
from typing import Any

from .antigravity_quota import (
    ANTIGRAVITY_QUOTA_OUTPUT_LIMIT,
    AntigravityQuotaSnapshot,
    QuotaUnknownReason,
    parse_antigravity_quota,
    unavailable_antigravity_quota,
)
from .opencode import LaunchSpec, OpenCodeUsage
from .util import ANSI, child_environment, secure_read_json

EXECUTOR = "antigravity"
EXPECTED_RESULTS = ("auto", "response", "worktree_changes")
CATALOG_FILENAME = "antigravity-catalog.json"
SLUG_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,127}")
QUOTA_TIMEOUT = 5.0
PROFILE_MAX_BYTES = 64 * 1024
EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})


@dataclass
class AntigravityUsage(OpenCodeUsage):
    terminal_observed: bool = False
    actual_model: str | None = None
    actual_effort: str | None = None
    diagnostic: str | None = None


def argv_prefix(binary: str, model: str) -> list[str]:
    return [
        binary,
        "--output-format",
        "stream-json",
        "--mode",
        "accept-edits",
        "--sandbox",
        "--settings",
        '{"useG1Credits":false}',
        "--model",
        model.removeprefix(f"{EXECUTOR}/"),
        "-p",
    ]


def build_launch(binary: str, task: dict[str, Any], workdir: Path) -> LaunchSpec:
    return LaunchSpec(
        argv=argv_prefix(binary, task["model"])
        + [
            "Task specification:\n\n"
            "This is the assigned worktree. Prefer workspace file tools. Use only commands allowed by the "
            "configured policy; a permission denial is a blocker, not a reason to run the command another way. "
            "Distinguish changes made from proposed changes and report checks actually run.\n\n" + task["prompt"]
        ],
        env={},
        cwd=str(workdir),
    )


def is_pool_path(workdir: Path) -> bool:
    return workdir.parent.name == ".antigravity-slots" and workdir.name in {"slot-1", "slot-2", "slot-3"}


def parse_models(output: str) -> list[str]:
    """Parse documented slug/label rows without assigning entitlement or effort."""
    models: set[str] = set()
    for line in ANSI.sub("", output).splitlines():
        # Labels are separated from slugs by aligned whitespace in the CLI.
        parts = re.split(r"\s{2,}|\t", line.strip(), maxsplit=1)
        if len(parts) == 2 and "-" in parts[0] and SLUG_RE.fullmatch(parts[0]) and parts[1]:
            models.add(parts[0])
    return sorted(models)


def _settings(home: Path) -> dict[str, Any] | None:
    return secure_read_json(
        home,
        home / ".gemini" / "antigravity-cli" / "settings.json",
        allowed_uids={getuid()},
        max_bytes=PROFILE_MAX_BYTES,
    )


def subscription_profile_error(home: Path) -> str | None:
    """Return a fixed diagnostic without exposing profile data or paths."""
    profile = _settings(home)
    if profile is None:
        return "antigravity_profile_cli_settings_unreadable"
    if profile.get("useG1Credits") is not False:
        return "antigravity_profile_credits_not_disabled"
    if not _personal_provider_config(profile):
        return "antigravity_profile_cli_provider_unverified"

    # Google also documents ADC under the shared Antigravity app config.
    shared_path = home / ".gemini" / "config" / "config.json"
    try:
        shared_path.lstat()
    except FileNotFoundError:
        return None
    except OSError:
        return "antigravity_profile_shared_settings_unreadable"
    shared = secure_read_json(home, shared_path, allowed_uids={getuid()}, max_bytes=PROFILE_MAX_BYTES)
    if shared is None:
        return "antigravity_profile_shared_settings_unreadable"
    settings = shared.get("userSettings", {})
    if (
        not isinstance(settings, dict)
        or not _personal_provider_config(shared)
        or not _personal_provider_config(settings)
    ):
        return "antigravity_profile_shared_provider_unverified"
    return None


def subscription_profile_ready(home: Path) -> bool:
    """Check only explicit CLI settings, never credential files or cached tokens."""
    return subscription_profile_error(home) is None


def workspace_policy_error(home: Path, workdir: Path, *, require_trusted: bool) -> str | None:
    """Read the operator's policy; never add trust or edit CLI settings."""
    settings = _settings(home)
    if settings is None:
        return "antigravity_profile_unverified"
    if (
        settings.get("toolPermission", "request-review") not in ("request-review", "strict")
        or settings.get("allowNonWorkspaceAccess", False) is not False
    ):
        return "antigravity_policy_unverified"
    trusted = settings.get("trustedWorkspaces", [])
    if not isinstance(trusted, list):
        return "antigravity_policy_unverified"
    for entry in trusted:
        if not isinstance(entry, str) or not Path(entry).is_absolute() or any(ch in entry for ch in "*?[]"):
            return "antigravity_policy_unverified"
        try:
            path = Path(entry).resolve()
        except (OSError, RuntimeError, ValueError):
            return "antigravity_policy_unverified"
        if path != workdir and workdir.is_relative_to(path):
            return "antigravity_policy_unverified"
    if require_trusted and str(workdir) not in trusted:
        return "antigravity_workspace_untrusted"
    return None


def _personal_provider_config(settings: dict[str, Any]) -> bool:
    endpoints = ("geminiApiEndpoint", "geminiAPIEndpoint", "vertexEndpoint")
    return (
        settings.get("enableAdc", False) is False
        and settings.get("modelProvider") in (None, "")
        and all(settings.get(key) in (None, "") for key in endpoints)
    )


def _probe(binary: str, home: Path, argument: str, timeout: int) -> str | None:
    try:
        # Probe under the isolated worker UID and do not load a task repo here.
        with subprocess.Popen(
            [binary, argument],
            cwd=home,
            env={**child_environment(home=str(home)), "AGY_CLI_DISABLE_AUTO_UPDATE": "true"},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            errors="replace",
            start_new_session=True,
        ) as process:
            try:
                stdout, _ = process.communicate(timeout=timeout)
            finally:
                with suppress(OSError):
                    os.killpg(process.pid, signal.SIGKILL)
        return stdout if process.returncode == 0 else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def observe_quota(
    binary: str, home: Path, *, tmpdir: Path | None = None, timeout: float = QUOTA_TIMEOUT
) -> AntigravityQuotaSnapshot:
    """Bound time and memory; report a fresh account-level result, never raw output."""

    def unavailable(reason: QuotaUnknownReason) -> AntigravityQuotaSnapshot:
        return unavailable_antigravity_quota(reason, measured_at=datetime.now(timezone.utc))

    if not subscription_profile_ready(home):
        return unavailable("profile_unverified")
    stdout = b""
    deadline = time.monotonic() + timeout
    try:
        process = subprocess.Popen(
            [binary, "usage", "--output-format", "text"],
            cwd=home,
            env={
                **child_environment(home=str(home), tmpdir=str(tmpdir) if tmpdir is not None else None),
                "AGY_CLI_DISABLE_AUTO_UPDATE": "true",
            },
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except (OSError, ValueError):
        return unavailable("spawn_failed")

    with process:
        try:
            assert process.stdout is not None
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                while len(stdout) <= ANTIGRAVITY_QUOTA_OUTPUT_LIMIT:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not selector.select(remaining):
                        return unavailable("timeout")
                    chunk = os.read(process.stdout.fileno(), ANTIGRAVITY_QUOTA_OUTPUT_LIMIT + 1 - len(stdout))
                    if not chunk:
                        returncode = process.wait(timeout=max(0.0, deadline - time.monotonic()))
                        if returncode != 0:
                            return unavailable("nonzero_exit")
                        if not stdout.strip():
                            return unavailable("empty_output")
                        return parse_antigravity_quota(
                            ANSI.sub("", stdout.decode("utf-8-sig", errors="replace")),
                            returncode=returncode,
                            measured_at=datetime.now(timezone.utc),
                        )
                    stdout += chunk
            return unavailable("output_limit_exceeded")
        except subprocess.TimeoutExpired:
            return unavailable("timeout")
        except OSError:
            return unavailable("capture_failed")
        finally:
            with suppress(OSError):
                os.killpg(process.pid, signal.SIGKILL)


def catalog(binary: str, home: Path) -> tuple[list[str] | None, str | None]:
    models = parse_models(_probe(binary, home, "models", 10) or "") or None
    output = ANSI.sub("", _probe(binary, home, "--version", 3) or "").strip()
    version = output if re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:[+.-][a-zA-Z0-9.-]+)?", output) else None
    return models, version


def _events(path: Path, *, head_bytes: int | None = None):
    try:
        with path.open("rb") as stream:
            lines = stream if head_bytes is None else stream.read(head_bytes).splitlines()
            for line in lines:
                try:
                    value = json.loads(line.decode("utf-8", errors="replace"))
                except ValueError:
                    continue
                if isinstance(value, dict):
                    yield value
    except OSError:
        return


def read_session_id(path: Path) -> str | None:
    for event in _events(path, head_bytes=64 * 1024):
        if event.get("event") == "init":
            value = event.get("conversation_id")
            return value if isinstance(value, str) and SLUG_RE.fullmatch(value) else None
    return None


def classify_diagnostics(text: str) -> str | None:
    text = text.casefold()
    if "authentication required" in text or "not authenticated" in text:
        return "antigravity_authentication_required"
    if re.search(r"\b429\b", text) or "resource_exhausted" in text:
        return "antigravity_quota_or_rate_limit"
    if ("workspace" in text or "worktree" in text) and (
        "untrusted workspace" in text or "workspace is not trusted" in text or "trust this workspace" in text
    ):
        return "antigravity_workspace_untrusted"
    if any(
        phrase in text
        for phrase in (
            "permission denied",
            "requires approval",
            "permission to execute",
            "user denied permission",
            "permission check failed",
        )
    ):
        return "antigravity_permission_denied"
    return None


DIAGNOSTICS = (
    "antigravity_authentication_required",
    "antigravity_quota_or_rate_limit",
    "antigravity_workspace_untrusted",
    "antigravity_permission_denied",
)


def normalize_outcome(value: object) -> dict[str, str | bool | None] | None:
    """Expose only fixed status enums and booleans from the isolated worker."""
    if not isinstance(value, dict):
        return None
    worktree, response, diagnostic = (value.get(name) for name in ("worktree", "response_present", "diagnostic"))
    normalized = {
        "worktree": worktree if worktree in ("changes_present", "no_changes", "unknown") else "unknown",
        "response_present": response if type(response) is bool else False,
        "diagnostic": diagnostic if diagnostic in DIAGNOSTICS else None,
    }
    if "patch" in value:
        patch = value["patch"]
        normalized["patch"] = patch if patch in ("observed", "none", "unknown") else "unknown"
    return normalized


def expected_result_failure(expected: str, outcome: dict | None) -> str | None:
    evidence = outcome or {}
    if expected == "worktree_changes" and not (
        evidence.get("patch") == "observed" and evidence.get("worktree") == "changes_present"
    ):
        return (
            "antigravity_expected_patch_missing"
            if evidence.get("patch") == "none"
            else "antigravity_expected_patch_unverified"
        )
    if expected == "response" and evidence.get("response_present") is not True:
        return "antigravity_expected_response_missing"
    return None


# Seen in v1.5.24 task history; output has no reliable generic exit status.
# Allow only the anchored provider envelope for run_command when no error field exists.
_PERMISSION_ENVELOPE = re.compile(
    r"\Apermission check failed[\s:]+(?:[^\r\n]{0,800}?\b)?user denied permission(?:\b|\Z)", re.I
)


def _tool_diagnostic(tool: dict) -> str | None:
    error = tool.get("error")
    if isinstance(error, str) and error:
        return classify_diagnostics(error[:8192])
    output = tool.get("output")
    if tool.get("name") == "run_command" and isinstance(output, str) and _PERMISSION_ENVELOPE.match(output[:1024]):
        return "antigravity_permission_denied"
    return None


def classify_stderr(text: str) -> str | None:
    for line in text.splitlines():
        # Restrict free-form stderr similarly: a bare code or arbitrary command
        # output is not positive evidence of an infrastructure denial.
        if _PERMISSION_ENVELOPE.match(line) or re.match(
            r"^(?:error: )?(?:authentication required|not authenticated|untrusted workspace|"
            r"workspace is not trusted|trust this workspace|tool requires approval|"
            r"(?:http(?: error)?|status(?: code)?)[ :]+429|resource_exhausted)(?:\b|$)",
            line.strip(),
            re.I,
        ):
            return classify_diagnostics(line[:8192])
    return None


def parse_output(path: Path, *, summary_limit: int = 64 * 1024) -> AntigravityUsage:
    usage = AntigravityUsage(errors=[])
    for event in _events(path):
        event_type = event.get("event")
        if event_type == "init":
            conversation = event.get("conversation_id")
            if isinstance(conversation, str) and SLUG_RE.fullmatch(conversation):
                usage.session_id = conversation
            details = event.get("init")
            if not isinstance(details, dict):
                continue
            model = details.get("model")
            effort = details.get("effort")
            if isinstance(model, str) and SLUG_RE.fullmatch(model):
                usage.actual_model = f"{EXECUTOR}/{model}"
            if isinstance(effort, str) and effort in EFFORTS:
                usage.actual_effort = effort
        elif event_type == "step_update":
            step = event.get("step_update")
            if not isinstance(step, dict) or step.get("step_type") != "tool" or step.get("state") != "DONE":
                continue
            tool = step.get("tool_info")
            if isinstance(tool, dict):
                diagnostic = _tool_diagnostic(tool)
                if diagnostic:
                    usage.diagnostic = usage.diagnostic or diagnostic
        elif event_type == "result" and isinstance((result := event.get("result")), dict):
            end = result.get("status")
            usage.terminal_observed = isinstance(end, str) and bool(end)
            usage.provider_stop_reason = end if end in ("SUCCESS", "ERROR", "CANCELED", "CANCELLED") else None
            conversation = result.get("conversation_id")
            if isinstance(conversation, str) and SLUG_RE.fullmatch(conversation):
                usage.session_id = conversation
            if end != "SUCCESS":
                # Provider stderr/result may contain auth details; never copy it to events.
                error = result.get("error")
                if isinstance(error, str):
                    usage.diagnostic = classify_diagnostics(error[:8192]) or usage.diagnostic
                usage.errors = ["antigravity_cli_result_failed"]
                continue
            response = result.get("response")
            usage.summary = response[-summary_limit:] if isinstance(response, str) else None
            tokens = result.get("usage")
            if isinstance(tokens, dict):
                for field, key in (
                    ("input_tokens", "input_tokens"),
                    ("output_tokens", "output_tokens"),
                    ("cache_read_tokens", "cache_read_tokens"),
                    ("cache_write_tokens", "cache_write_tokens"),
                    ("reasoning_tokens", "thinking_tokens"),
                ):
                    value = tokens.get(key)
                    if type(value) is int and value >= 0:
                        setattr(usage, field, value)
    return usage
