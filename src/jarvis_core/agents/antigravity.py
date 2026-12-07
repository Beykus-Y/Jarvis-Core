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
CATALOG_FILENAME = "antigravity-catalog.json"
SLUG_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,127}")
EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})


@dataclass
class AntigravityUsage(OpenCodeUsage):
    terminal_observed: bool = False
    actual_model: str | None = None
    actual_effort: str | None = None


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
        argv=argv_prefix(binary, task["model"]) + ["Task specification:\n\n" + task["prompt"]],
        env={},
        cwd=str(workdir),
    )


def parse_models(output: str) -> list[str]:
    """Parse documented slug/label rows without assigning entitlement or effort."""
    models: set[str] = set()
    for line in ANSI.sub("", output).splitlines():
        # Labels are separated from slugs by aligned whitespace in the CLI.
        parts = re.split(r"\s{2,}|\t", line.strip(), maxsplit=1)
        if len(parts) == 2 and "-" in parts[0] and SLUG_RE.fullmatch(parts[0]) and parts[1]:
            models.add(parts[0])
    return sorted(models)


def subscription_profile_ready(home: Path) -> bool:
    """Check only explicit CLI settings, never credential files or cached tokens."""
    profile = secure_read_json(
        home,
        home / ".gemini" / "antigravity-cli" / "settings.json",
        allowed_uids={getuid()},
        max_bytes=64 * 1024,
    )
    if (
        not isinstance(profile, dict)
        or profile.get("useG1Credits") is not False
        or not _personal_provider_config(profile)
    ):
        return False

    # Google also documents ADC under the shared Antigravity app config.
    shared_path = home / ".gemini" / "config" / "config.json"
    try:
        shared_path.lstat()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    shared = secure_read_json(home, shared_path, allowed_uids={getuid()}, max_bytes=64 * 1024)
    if not isinstance(shared, dict):
        return False
    settings = shared.get("userSettings", {})
    return isinstance(settings, dict) and _personal_provider_config(shared) and _personal_provider_config(settings)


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


def observe_quota(binary: str, home: Path, *, timeout: float = 3.0) -> AntigravityQuotaSnapshot:
    """Bound time and memory; report a fresh account-level result, never raw output."""

    def unavailable(reason: QuotaUnknownReason) -> AntigravityQuotaSnapshot:
        return unavailable_antigravity_quota(reason, measured_at=datetime.now(timezone.utc))

    if not subscription_profile_ready(home):
        return unavailable("profile_unverified")
    stdout = b""
    deadline = time.monotonic() + timeout
    try:
        process = subprocess.Popen(
            [binary, "-p", "/usage", "--output-format", "text", "--settings", '{"useG1Credits":false}'],
            cwd=home,
            env={**child_environment(home=str(home)), "AGY_CLI_DISABLE_AUTO_UPDATE": "true"},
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
                            stdout.decode("ascii", errors="replace"),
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
    if "permission denied" in text or "requires approval" in text or "permission to execute" in text:
        return "antigravity_permission_denied"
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
        elif event_type == "result" and isinstance((result := event.get("result")), dict):
            end = result.get("status")
            usage.terminal_observed = isinstance(end, str) and bool(end)
            usage.provider_stop_reason = end if end in ("SUCCESS", "ERROR", "CANCELED", "CANCELLED") else None
            if end != "SUCCESS":
                # Provider stderr/result may contain auth details; never copy it to events.
                usage.errors = ["antigravity_cli_result_failed"]
                continue
            conversation = result.get("conversation_id")
            if isinstance(conversation, str) and SLUG_RE.fullmatch(conversation):
                usage.session_id = conversation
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
