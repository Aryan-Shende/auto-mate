"""Engine-neutral execution contract. Orchestration depends only on this module."""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import Field

from auto_mate.errors import FailureClass
from auto_mate.models import AgentRole, Effort, Model, RunStatus, Tier, Usage


class ExecutionRequest(Model):
    role: AgentRole
    prompt: str
    cwd: Path
    tier: Tier
    effort: Effort | None = None  # None = the tier's configured effort
    model_override: str | None = None  # user pin; bypasses the tier's model
    tools: list[str] | None = None  # built-in tools offered to the agent; None = derive from allowed_tools
    allowed_tools: list[str] = Field(default_factory=list)  # permission rules; anything else is denied
    disallowed_tools: list[str] = Field(default_factory=list)
    json_schema: dict[str, Any] | None = None
    timeout_seconds: int
    max_budget_usd: float | None = None


class ExecutionResult(Model):
    status: RunStatus
    failure_class: FailureClass | None = None
    error_message: str | None = None
    exit_code: int | None = None
    stdout: str = ""  # redacted
    stderr: str = ""  # redacted
    structured_output: dict[str, Any] | None = None
    result_text: str = ""
    cost_usd: float | None = None
    usage: Usage | None = None  # None when the engine reported none (a timeout kills it before it can answer)
    duration_seconds: float = 0.0
    model: str | None = None  # what was actually requested from the engine
    effort: str | None = None
    session_id: str | None = None
    permission_denials: list[Any] = Field(default_factory=list)
    command: list[str] = Field(default_factory=list)
    started_at: datetime
    completed_at: datetime

    @property
    def ok(self) -> bool:
        return self.status is RunStatus.SUCCEEDED


class Executor(ABC):
    """One non-interactive AI invocation. Implementations must never leave a child process
    running: on interruption they terminate it and re-raise."""

    @abstractmethod
    def execute(self, request: ExecutionRequest) -> ExecutionResult: ...
