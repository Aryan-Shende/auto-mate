"""Unit tests: loop controller decisions and retry policy."""

from __future__ import annotations

import pytest

from loop_engineering.errors import (
    AgentExecutionError,
    AgentOutputError,
    AgentTimeout,
    Cancelled,
    CheckTimeout,
    ConfigError,
    FailureClass,
    UsageLimitError,
)
from loop_engineering.loop import Action, LoopController
from loop_engineering.models import AgentRole, Evaluation, GateResult

LC = LoopController(maximum_iterations=5)


def ev(approve: bool, failed_gate: str | None = None, score: float = 90) -> Evaluation:
    gates = [GateResult(name="g1", passed=True, detail="")]
    if failed_gate:
        gates.append(GateResult(name=failed_gate, passed=False, detail=""))
    return Evaluation(criterion_scores={}, score_sources={}, total_score=score, gates=gates,
                      recommendation="approve" if approve else "iterate")  # fmt: skip


def test_passing_evaluation_goes_to_human_approval_not_completion():
    d = LC.after_evaluation(1, ev(True))
    assert d.action is Action.AWAIT_APPROVAL and d.failure_class is None


def test_failed_evaluation_iterates_until_the_maximum_then_stops():
    for n in range(1, 5):
        assert LC.after_evaluation(n, ev(False, "all_required_checks_pass")).action is Action.ITERATE
    last = LC.after_evaluation(5, ev(False, "all_required_checks_pass"))
    assert last.action is Action.STOP and last.failure_class is FailureClass.VERIFICATION
    assert "maximum iterations (5)" in last.reason and "all_required_checks_pass" in last.reason


def test_maximum_is_configurable_and_a_pass_on_the_last_iteration_still_passes():
    one = LoopController(1)
    assert one.after_evaluation(1, ev(False, "g")).action is Action.STOP
    assert one.after_evaluation(1, ev(True)).action is Action.AWAIT_APPROVAL


def test_high_score_with_failed_gate_never_approves():
    d = LC.after_evaluation(1, ev(False, "all_required_checks_pass", score=95))
    assert d.action is Action.ITERATE


@pytest.mark.parametrize(
    "error",
    [AgentExecutionError("exit 1"), AgentTimeout("slow"), UsageLimitError("limit"), ConfigError("bad"), CheckTimeout("check")],
)
def test_infrastructure_failures_never_retry(error):
    for role in AgentRole:
        d = LC.after_error(1, role, error)
        assert d.action is Action.STOP and d.failure_class is error.failure_class and not d.failure_class.retryable


def test_malformed_implementer_output_iterates_but_malformed_planner_or_verifier_output_stops():
    err = AgentOutputError("reply is not JSON")
    assert LC.after_error(1, AgentRole.IMPLEMENTER, err).action is Action.ITERATE
    assert LC.after_error(5, AgentRole.IMPLEMENTER, err).action is Action.STOP
    for role in (AgentRole.PLANNER, AgentRole.VERIFIER):
        d = LC.after_error(1, role, err)
        assert d.action is Action.STOP and d.failure_class is FailureClass.AGENT_EXECUTION


def test_interrupt_and_cancel_are_distinct_stops():
    assert LC.after_error(1, None, KeyboardInterrupt()).failure_class is FailureClass.INTERRUPTED
    assert LC.after_error(1, None, Cancelled("cancelled by user")).failure_class is FailureClass.USER_CANCELLATION


def test_unexpected_exceptions_are_recorded_as_internal_not_retried():
    d = LC.after_error(1, AgentRole.IMPLEMENTER, ValueError("bug"))
    assert d.action is Action.STOP and d.failure_class is FailureClass.INTERNAL and not d.failure_class.retryable
