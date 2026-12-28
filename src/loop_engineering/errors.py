"""Exception hierarchy and failure classification.

Every platform error carries a ``FailureClass`` so the loop controller can decide
whether a retry is legitimate (only IMPLEMENTATION / VERIFICATION failures are)
without inspecting message text.
"""

from __future__ import annotations

from enum import StrEnum


class FailureClass(StrEnum):
    IMPLEMENTATION = "implementation"
    VERIFICATION = "verification"
    AGENT_EXECUTION = "agent_execution"
    TIMEOUT = "timeout"
    CONFIGURATION = "configuration"
    USER_CANCELLATION = "user_cancellation"
    USAGE_LIMIT = "usage_limit"
    INTERRUPTED = "interrupted"
    INTERNAL = "internal"

    @property
    def retryable(self) -> bool:
        return self in (FailureClass.IMPLEMENTATION, FailureClass.VERIFICATION)


class LoopEngineeringError(Exception):
    failure_class: FailureClass = FailureClass.AGENT_EXECUTION

    def __init__(self, message: str, *, failure_class: FailureClass | None = None) -> None:
        super().__init__(message)
        if failure_class is not None:
            self.failure_class = failure_class


class ConfigError(LoopEngineeringError):
    failure_class = FailureClass.CONFIGURATION


class IsolationError(LoopEngineeringError):
    """Safe repository isolation could not be established."""

    failure_class = FailureClass.CONFIGURATION


class GitError(LoopEngineeringError):
    failure_class = FailureClass.CONFIGURATION


class InvalidTransition(LoopEngineeringError):
    failure_class = FailureClass.CONFIGURATION


class NotFoundError(LoopEngineeringError):
    failure_class = FailureClass.CONFIGURATION


class AgentExecutionError(LoopEngineeringError):
    failure_class = FailureClass.AGENT_EXECUTION


class AgentTimeout(AgentExecutionError):
    failure_class = FailureClass.TIMEOUT


class UsageLimitError(AgentExecutionError):
    failure_class = FailureClass.USAGE_LIMIT


class BudgetExceeded(AgentExecutionError):
    """The task's total estimated spend cap is used up."""


class CheckTimeout(LoopEngineeringError):
    """A verification command exceeded its timeout: infrastructure-level, never retried blindly."""

    failure_class = FailureClass.TIMEOUT


class IntegrationError(LoopEngineeringError):
    """An external system (e.g. Plane) rejected or could not complete a request."""


class AgentOutputError(LoopEngineeringError):
    """Agent returned output that fails schema validation."""

    failure_class = FailureClass.IMPLEMENTATION


class Cancelled(LoopEngineeringError):
    failure_class = FailureClass.USER_CANCELLATION
