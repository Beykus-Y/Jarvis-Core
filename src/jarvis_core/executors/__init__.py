"""Executor adapters and the explicit registry."""

from .base import (
    ExecutionRequest,
    ExecutionResult,
    ExecutorAdapter,
    ExecutorCapabilities,
    ExecutorRegistry,
)
from .simulation import SIMULATION_MESSAGE, SimulatedTestExecutor

__all__ = [
    "ExecutionRequest",
    "ExecutionResult",
    "ExecutorAdapter",
    "ExecutorCapabilities",
    "ExecutorRegistry",
    "SIMULATION_MESSAGE",
    "SimulatedTestExecutor",
]
