"""Safe simulated executor used by stage 0.1 test tasks."""

from __future__ import annotations

from .base import ExecutionRequest, ExecutionResult, ExecutorCapabilities

SIMULATION_MESSAGE = "Safe simulated test task completed. No AI model or external tool was invoked."


class SimulatedTestExecutor:
    name = "test.simulated"
    capabilities = ExecutorCapabilities(
        name="test.simulated",
        real_ai_models=False,
        arbitrary_shell=False,
        arbitrary_file_access=False,
        outbound_network=False,
        max_delay_seconds=60.0,
    )

    async def execute(self, request: ExecutionRequest) -> ExecutionResult:
        output = {
            "message": SIMULATION_MESSAGE,
            "label": request.label,
            "simulated": True,
            "completed_at": request.completed_at,
        }
        return ExecutionResult(output=output, summary=SIMULATION_MESSAGE)

    def describe(self) -> dict[str, object]:
        return {
            "name": self.name,
            "capabilities": self.capabilities.as_dict(),
            "implemented": True,
            "simulation_only": True,
        }
