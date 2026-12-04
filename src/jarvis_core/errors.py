"""Typed exceptions shared across Jarvis Core."""

from __future__ import annotations

from dataclasses import dataclass


class JarvisError(Exception):
    """Base class for expected Jarvis Core failures."""


class ConfigurationError(JarvisError):
    """Invalid local configuration."""


class TaskNotFoundError(JarvisError):
    """A requested task does not exist."""


@dataclass
class WebhookError(JarvisError):
    """A webhook destination failed validation or delivery.

    ``reason`` is the stable, categorized value exposed to MCP clients. Raw
    exception text is intentionally kept out of protocol responses and logs
    that could contain secrets.
    """

    reason: str
    detail: str = ""
    permanent: bool = False

    def __str__(self) -> str:
        return f"{self.reason}: {self.detail}" if self.detail else self.reason


class CallbackVerificationError(JarvisError):
    """The subscriber's callback URL did not pass the signed challenge."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class InvalidSubscriptionUrl(JarvisError):
    """A callback URL is statically invalid for this server."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class InvalidEventArguments(JarvisError):
    """Subscription arguments do not match the event's input schema."""


class SubscriptionLimitReached(JarvisError):
    """The per-principal active subscription quota is exhausted."""

    def __init__(self, limit: int) -> None:
        super().__init__("subscription limit reached")
        self.limit = limit
