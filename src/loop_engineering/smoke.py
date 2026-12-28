"""Optional live check of the real Claude Code integration (one cheap structured call)."""

from __future__ import annotations

import tempfile
from pathlib import Path

from loop_engineering.errors import AgentExecutionError
from loop_engineering.executors.base import ExecutionRequest, ExecutionResult, Executor
from loop_engineering.models import AgentRole, Tier

SCHEMA = {
    "type": "object",
    "properties": {"ok": {"type": "boolean"}, "echo": {"type": "string"}},
    "required": ["ok", "echo"],
    "additionalProperties": False,
}
EXPECTED = {"ok": True, "echo": "loop-engineering-smoke"}


def run_smoke(executor: Executor, timeout_seconds: int = 120) -> ExecutionResult:
    with tempfile.TemporaryDirectory() as scratch:
        request = ExecutionRequest(
            role=AgentRole.PLANNER,
            prompt='Return ok=true and echo="loop-engineering-smoke". Do nothing else.',
            cwd=Path(scratch),
            tier=Tier.ECONOMY,
            json_schema=SCHEMA,
            timeout_seconds=timeout_seconds,
            max_budget_usd=0.25,
        )
        result = executor.execute(request)
    if not result.ok:
        raise AgentExecutionError(f"smoke call failed ({result.failure_class}): {result.error_message}")
    if result.structured_output != EXPECTED:
        raise AgentExecutionError(f"unexpected structured output: {result.structured_output!r}")
    return result
