"""Token and cost accounting: totals per role and model, repairs, calls that reported nothing, and approved tasks."""

from __future__ import annotations

from datetime import timedelta

import pytest

from conftest import make_task
from auto_mate.models import AgentExecution, AgentRole, ModelTokens, TaskStatus, Usage, utcnow
from auto_mate.stats import summarize

START = utcnow()


def execution(role=AgentRole.IMPLEMENTER, *, cost=None, usage=None, attempt=1, seconds=None) -> AgentExecution:
    return AgentExecution(task_id="t1", agent_role=role, cost_usd=cost, usage=usage, attempt=attempt, started_at=START,
                          completed_at=None if seconds is None else START + timedelta(seconds=seconds))  # fmt: skip


def used(model="sonnet", cost=None, **tokens) -> Usage:
    return Usage(models={model: ModelTokens(cost_usd=cost, **tokens)})


def test_totals_split_by_role_and_by_model():
    implementer = Usage(models={"sonnet": ModelTokens(input=100, output=200, cost_usd=2.5), "haiku": ModelTokens(input=5, output=6, cost_usd=0.5)})
    s = summarize([], [
        execution(AgentRole.PLANNER, cost=1.0, seconds=60, usage=used("sonnet", 1.0, input=10, output=20, cache_read=30, cache_write=40)),
        execution(AgentRole.IMPLEMENTER, cost=3.0, seconds=120, usage=implementer),
    ])  # fmt: skip
    assert (s.total.calls, s.total.input, s.total.output, s.total.cache_read, s.total.cache_write) == (2, 115, 226, 30, 40)
    assert s.total.cost_usd == 4.0 and s.total.seconds == 180
    assert s.by_role["planner"].input == 10 and s.by_role["implementer"].input == 105  # both models of that one call
    assert (s.by_model["sonnet"].input, s.by_model["sonnet"].cost_usd) == (110, 3.5)
    assert (s.by_model["haiku"].output, s.by_model["haiku"].cost_usd) == (6, 0.5)


def test_repairs_are_counted_and_calls_without_data_are_counted_not_guessed():
    s = summarize([], [
        execution(usage=used(input=10), cost=0.1),
        execution(attempt=2, usage=used(input=20), cost=0.2),
        execution(cost=None),  # timed out: nothing reported
        execution(cost=0.3),  # recorded before token tracking: the cost is known, the tokens are not
    ])  # fmt: skip
    assert (s.total.calls, s.total.repairs, s.total.no_data) == (4, 1, 2)
    assert s.total.input == 30 and s.total.cost_usd == pytest.approx(0.6)  # unknown tokens are left out, never estimated


def test_a_call_that_is_still_running_adds_no_time():
    assert summarize([], [execution(seconds=None)]).total.seconds == 0


def test_task_outcomes_are_counted():
    tasks = [make_task(f"t{i}", status=status) for i, status in enumerate(
        [TaskStatus.COMPLETED, TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.AWAITING_APPROVAL])]  # fmt: skip
    s = summarize(tasks, [])
    assert (s.tasks, s.approved, s.failed) == (4, 2, 1)


def test_an_empty_history_is_all_zeros():
    s = summarize([], [])
    assert (s.tasks, s.total.calls, s.by_role, s.by_model) == (0, 0, {}, {})
