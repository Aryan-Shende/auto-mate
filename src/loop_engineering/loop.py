"""Loop controller: pure decisions about what happens after an evaluation or an error.

No I/O and no engine knowledge. Retries are never blind: only implementation/verification
failures iterate, and never beyond the configured maximum.
"""

from __future__ import annotations

from enum import StrEnum

from loop_engineering.errors import AgentOutputError, Cancelled, FailureClass, LoopEngineeringError
from loop_engineering.models import AgentRole, Evaluation, Model


class Action(StrEnum):
    AWAIT_APPROVAL = "await_approval"
    ITERATE = "iterate"
    STOP = "stop"


class Decision(Model):
    action: Action
    failure_class: FailureClass | None = None
    reason: str = ""


class LoopController:
    def __init__(self, maximum_iterations: int) -> None:
        self.maximum_iterations = maximum_iterations

    def after_evaluation(self, iteration: int, evaluation: Evaluation) -> Decision:
        if evaluation.recommendation == "approve":
            return Decision(action=Action.AWAIT_APPROVAL, reason=f"all mandatory gates passed, score {evaluation.total_score:.0f}")
        failed = ", ".join(g.name for g in evaluation.gates if not g.passed) or "none (score below threshold)"
        if iteration >= self.maximum_iterations:
            return Decision(
                action=Action.STOP, failure_class=FailureClass.VERIFICATION,
                reason=f"maximum iterations ({self.maximum_iterations}) reached; still failing: {failed}; score {evaluation.total_score:.0f}",
            )  # fmt: skip
        return Decision(action=Action.ITERATE, failure_class=FailureClass.VERIFICATION, reason=f"failed gates: {failed}")

    def after_error(self, iteration: int, role: AgentRole | None, error: BaseException) -> Decision:
        if isinstance(error, KeyboardInterrupt):
            return Decision(action=Action.STOP, failure_class=FailureClass.INTERRUPTED, reason="interrupted by user (Ctrl-C)")
        if isinstance(error, Cancelled):
            return Decision(action=Action.STOP, failure_class=FailureClass.USER_CANCELLATION, reason=str(error))
        if not isinstance(error, LoopEngineeringError):
            return Decision(action=Action.STOP, failure_class=FailureClass.INTERNAL, reason=f"internal error: {error!r}")
        # Only retryable failure classes (implementation / verification) may start another iteration, and only the
        # implementer can act on feedback. Malformed planner/verifier output cannot be fixed by re-running the
        # implementer, so it stops as an agent execution failure.
        if isinstance(error, AgentOutputError) and role is not AgentRole.IMPLEMENTER:
            return Decision(action=Action.STOP, failure_class=FailureClass.AGENT_EXECUTION, reason=f"{role.value if role else 'agent'} returned malformed output: {error}")
        if error.failure_class.retryable and role is AgentRole.IMPLEMENTER:
            if iteration < self.maximum_iterations:
                return Decision(action=Action.ITERATE, failure_class=error.failure_class, reason=str(error))
            return Decision(
                action=Action.STOP, failure_class=error.failure_class,
                reason=f"maximum iterations ({self.maximum_iterations}) reached; last implementer error: {error}",
            )  # fmt: skip
        return Decision(action=Action.STOP, failure_class=error.failure_class, reason=str(error))
