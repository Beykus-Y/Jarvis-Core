"""Executor adapter contract.

Stage 0.1 ships only a safe simulation adapter. Real provider adapters will
implement this interface and must declare their capabilities explicitly; no
provider may be silently substituted for another.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable


@dataclass(frozen=True)
class ExecutorCapabilities:
    name: str
    real_ai_models: bool = False
    arbitrary_shell: bool = False
    arbitrary_file_access: bool = False
    outbound_network: bool = False
    max_delay_seconds: float = 60.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "real_ai_models": self.real_ai_models,
            "arbitrary_shell": self.arbitrary_shell,
            "arbitrary_file_access": self.arbitrary_file_access,
            "outbound_network": self.outbound_network,
            "max_delay_seconds": self.max_delay_seconds,
        }


@dataclass(frozen=True)
class ExecutionRequest:
    task_id: str
    label: str | None
    completed_at: str
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ExecutionResult:
    output: dict[str, Any]
    summary: str


@runtime_checkable
class ExecutorAdapter(Protocol):
    name: str
    capabilities: ExecutorCapabilities

    async def execute(self, request: ExecutionRequest) -> ExecutionResult:
        """Execute one bounded task and return a serializable result."""
        ...


class ExecutorRegistry:
    """Explicit registry. Lookup by name is intentional; there is no fallback provider."""

    def __init__(self) -> None:
        self._adapters: dict[str, ExecutorAdapter] = {}

    def register(self, adapter: ExecutorAdapter) -> None:
        if adapter.name in self._adapters:
            raise ValueError(f"Executor adapter already registered: {adapter.name}")
        self._adapters[adapter.name] = adapter

    def get(self, name: str) -> ExecutorAdapter:
        try:
            return self._adapters[name]
        except KeyError as exc:
            raise KeyError(f"Unknown executor adapter: {name}") from exc

    def names(self) -> list[str]:
        return sorted(self._adapters)
