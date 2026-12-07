"""OpenCode CLI adapter.

Verified against OpenCode v2.4.4:
  opencode run --standalone --auto --format json --model provider/model
  opencode --version
  opencode session export <session> --sanitize

OpenCode emits JSONL events. ``step_finish`` carries token/cost data and
``sessionID`` is present on events. No flags are passed unless they appear in
that CLI's help; reasoning is the documented ``provider/model#variant`` model
suffix.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..config import Settings
from .util import child_environment, subscription_for_model

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class LaunchSpec:
    argv: list[str]
    env: dict[str, str]
    cwd: str


@dataclass
class OpenCodeUsage:
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    reasoning_tokens: int | None = None
    steps: int | None = None
    cost_usd: float | None = None
    requests: int | None = None
    provider_stop_reason: str | None = None
    session_id: str | None = None
    summary: str | None = None
    errors: list[str] | None = None


def _sum_optional(left: int | None, right: Any) -> int | None:
    try:
        value = int(right)
    except (TypeError, ValueError):
        return left
    return (left or 0) + value


def read_session_id(path: Path, *, head_bytes: int = 64 * 1024) -> str | None:
    try:
        with path.open("rb") as handle:
            head = handle.read(head_bytes).decode("utf-8", errors="replace")
    except OSError:
        return None
    for line in head.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and isinstance(event.get("sessionID"), str):
            return event["sessionID"]
    return None


def parse_jsonl_stdout(
    path: Path,
    *,
    summary_limit: int = 64 * 1024,
) -> OpenCodeUsage:
    """Stream the complete JSONL file; only the summary text is bounded."""

    usage = OpenCodeUsage(errors=[])
    if not path.exists():
        return usage
    summary_parts: deque[str] = deque()
    summary_chars = 0
    try:
        with path.open("rb") as handle:
            for raw_line in handle:
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                session_id = event.get("sessionID")
                if isinstance(session_id, str) and not usage.session_id:
                    usage.session_id = session_id
                event_type = event.get("type")
                part = event.get("part") if isinstance(event.get("part"), dict) else {}
                if event_type == "text" and isinstance(part.get("text"), str):
                    text = part["text"]
                    if len(text) > summary_limit:
                        text = text[-summary_limit:]
                    summary_parts.append(text)
                    summary_chars += len(text)
                    while summary_chars > summary_limit and summary_parts:
                        removed = summary_parts.popleft()
                        summary_chars -= len(removed)
                elif event_type == "step_finish":
                    usage.steps = (usage.steps or 0) + 1
                    tokens = part.get("tokens") if isinstance(part.get("tokens"), dict) else {}
                    usage.input_tokens = _sum_optional(usage.input_tokens, tokens.get("input"))
                    usage.output_tokens = _sum_optional(usage.output_tokens, tokens.get("output"))
                    cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
                    usage.cache_read_tokens = _sum_optional(usage.cache_read_tokens, cache.get("read"))
                    usage.cache_write_tokens = _sum_optional(usage.cache_write_tokens, cache.get("write"))
                    usage.reasoning_tokens = _sum_optional(usage.reasoning_tokens, tokens.get("reasoning"))
                    if isinstance(part.get("cost"), (int, float)):
                        usage.cost_usd = float(usage.cost_usd or 0.0) + float(part["cost"])
                    if isinstance(part.get("reason"), str):
                        usage.provider_stop_reason = part["reason"]
                elif event_type == "error":
                    error = event.get("error")
                    if isinstance(error, dict):
                        message = error.get("message") or error.get("name")
                    else:
                        message = str(error) if error else None
                    if message:
                        usage.errors.append(str(message)[:1000])
    except OSError:
        return usage
    summary = "".join(summary_parts).strip()
    usage.summary = summary or None
    return usage


class OpenCodeAdapter:
    name = "opencode"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.binary = settings.opencode_binary

    def build_launch(self, *, task: dict[str, Any], workdir: Path, tmpdir: Path) -> LaunchSpec:
        model = task["model"]
        if task.get("reasoning"):
            model = f"{model}#{task['reasoning']}"
        title = f"Jarvis {task['id']}"
        prompt = "Task specification:\n\n" + task["prompt"]
        argv = [
            self.binary,
            "run",
            "--standalone",
            "--auto",
            "--archived",
            "--format",
            "json",
            "--model",
            model,
            "--title",
            title,
            prompt,
        ]
        env = child_environment(home=os.environ.get("HOME"), tmpdir=str(tmpdir))
        env["GIT_CONFIG_COUNT"] = "1"
        env["GIT_CONFIG_KEY_0"] = "safe.directory"
        env["GIT_CONFIG_VALUE_0"] = str(workdir.resolve())
        return LaunchSpec(argv=argv, env=env, cwd=str(workdir))

    def version(self) -> tuple[str | None, bool, str | None]:
        env = child_environment(home=os.environ.get("HOME"))
        try:
            result = subprocess.run(
                [self.binary, "--version"],
                capture_output=True,
                text=True,
                timeout=15,
                env=env,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return None, False, type(exc).__name__
        if result.returncode != 0:
            return None, False, (result.stderr or result.stdout).strip()[:300]
        return (result.stdout or result.stderr).strip()[:200] or None, True, None

    def available_models(self) -> list[str] | None:
        env = child_environment(home=os.environ.get("HOME"))
        try:
            result = subprocess.run(
                [self.binary, "models"],
                capture_output=True,
                text=True,
                timeout=30,
                env=env,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if result.returncode != 0:
            return None
        models = [line.strip() for line in result.stdout.splitlines() if line.strip() and "/" in line]
        return models or None

    def export_session(self, *, session_id: str, workdir: Path, output: Path) -> bool:
        env = child_environment(home=os.environ.get("HOME"))
        try:
            result = subprocess.run(
                [self.binary, "session", "export", session_id, "--sanitize"],
                cwd=workdir,
                capture_output=True,
                timeout=self.settings.agent_session_export_timeout_seconds,
                env=env,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            logger.info("OpenCode session export failed for %s: %s", session_id, type(exc).__name__)
            return False
        if result.returncode != 0:
            return False
        output.write_bytes(result.stdout)
        return True

    @staticmethod
    def session_export_info(path: Path) -> dict[str, Any] | None:
        if not path.exists():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        info = payload.get("info") if isinstance(payload, dict) else None
        if not isinstance(info, dict):
            return None
        model = info.get("model") if isinstance(info.get("model"), dict) else {}
        tokens = info.get("tokens") if isinstance(info.get("tokens"), dict) else {}
        cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
        provider = model.get("providerID")
        model_id = model.get("id")
        actual_model = f"{provider}/{model_id}" if provider and model_id else None
        return {
            "session_id": info.get("id"),
            "actual_model": actual_model,
            "actual_variant": model.get("variant"),
            "input_tokens": tokens.get("input"),
            "output_tokens": tokens.get("output"),
            "reasoning_tokens": tokens.get("reasoning"),
            "cache_read_tokens": cache.get("read"),
            "cache_write_tokens": cache.get("write"),
            "cost_usd": info.get("cost"),
            "outcome": info.get("outcome"),
            "message_count": len(payload.get("messages", [])) if isinstance(payload.get("messages"), list) else None,
        }

    def subscription(self, model: str) -> str | None:
        return subscription_for_model(model)

    def describe(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "binary": self.binary,
            "allowed_models": list(self.settings.opencode_allowed_models),
            "verified_cli_version": "2.4.4",
            "reasoning_parameter": "model#variant",
        }
