"""Integration tests: SQLite persistence."""

from __future__ import annotations

import sqlite3

import pytest

from conftest import make_task
from auto_mate.errors import InvalidTransition, NotFoundError
from auto_mate.models import (
    AgentExecution,
    AgentRole,
    FinalResult,
    Iteration,
    ModelTokens,
    RunStatus,
    TaskStatus as S,
    Usage,
    VerificationResult,
)
from auto_mate.store import Store


def test_task_round_trips_every_field(store: Store):
    store.create_task(make_task())
    store.update_task("t1", base_sha="abc", branch="auto-mate/t1", pid=42)
    store.transition("t1", S.FAILED, "boom", failure_class="timeout", failure_reason="slow",
                     final_result=FinalResult(outcome="FAILED", iterations=1, failed_gates=["g"]))  # fmt: skip
    task = store.get_task("t1")
    assert task.status is S.FAILED and task.base_sha == "abc" and task.pid == 42
    assert task.acceptance_criteria == ["greet() returns a string"]
    assert task.final_result and task.final_result.failed_gates == ["g"]
    assert task.failure_class == "timeout"


def test_missing_task_is_not_found(store: Store):
    with pytest.raises(NotFoundError):
        store.get_task("nope")


def test_illegal_transition_is_rejected_and_nothing_is_persisted(store: Store):
    store.create_task(make_task())
    with pytest.raises(InvalidTransition):
        store.transition("t1", S.COMPLETED, base_sha="should-not-stick")
    task = store.get_task("t1")
    assert task.status is S.CREATED and task.base_sha is None
    assert len(store.transitions("t1")) == 1


def test_transitions_are_persisted_with_reasons(store: Store):
    store.create_task(make_task())
    store.transition("t1", S.PLANNING, "start")
    store.transition("t1", S.FAILED, "interrupted")
    trail = [(t.from_status, t.to_status, t.reason) for t in store.transitions("t1")]
    assert trail == [(None, S.CREATED, "created"), (S.CREATED, S.PLANNING, "start"), (S.PLANNING, S.FAILED, "interrupted")]


def test_terminal_task_only_reenters_through_explicit_recovery(store: Store):
    store.create_task(make_task())
    store.transition("t1", S.PLANNING)
    store.transition("t1", S.FAILED, "interrupted")
    with pytest.raises(InvalidTransition):
        store.transition("t1", S.PLANNING)
    assert store.transition("t1", S.PLANNING, "resume", recovery=True).status is S.PLANNING


def test_unknown_update_field_is_rejected(store: Store):
    store.create_task(make_task())
    with pytest.raises(ValueError, match="unknown tasks fields"):
        store.update_task("t1", status_x="no")


def test_iterations_executions_and_verifications_link_up(store: Store):
    store.create_task(make_task())
    it = store.create_iteration(Iteration(task_id="t1", iteration_number=1))
    ex = store.create_execution(AgentExecution(task_id="t1", iteration_id=it.iteration_id, agent_role=AgentRole.IMPLEMENTER,
                                               tier="standard", model="sonnet", effort="medium", routing_reason="first pass"))  # fmt: skip
    store.update_execution(ex.execution_id, execution_status=RunStatus.SUCCEEDED, exit_code=0, cost_usd=0.5)
    store.add_verification(VerificationResult(task_id="t1", iteration_id=it.iteration_id, check_name="tests", status=RunStatus.FAILED, exit_code=1))
    store.update_iteration(it.iteration_id, verification_status="failed", evaluation_score=42.0, feedback="{}")

    [got_it] = store.list_iterations("t1")
    assert got_it.verification_status == "failed" and got_it.evaluation_score == 42.0
    [got_ex] = store.list_executions("t1", AgentRole.IMPLEMENTER)
    assert got_ex.execution_status is RunStatus.SUCCEEDED and got_ex.model == "sonnet" and got_ex.exit_code == 0
    assert store.list_executions("t1", AgentRole.PLANNER) == []
    assert store.list_verifications("t1", it.iteration_id)[0].check_name == "tests"
    assert store.task_cost("t1") == 0.5


def test_token_usage_and_attempt_round_trip(store: Store):
    store.create_task(make_task())
    usage = Usage(models={"m": ModelTokens(input=1, output=2, cache_read=3, cache_write=4, cost_usd=0.5)}, turns=2, api_ms=900)
    repair = store.create_execution(AgentExecution(task_id="t1", agent_role=AgentRole.PLANNER, attempt=2))
    store.update_execution(repair.execution_id, usage=usage)
    store.create_execution(AgentExecution(task_id="t1", agent_role=AgentRole.PLANNER))
    got_repair, got_first = store.list_executions("t1")
    assert (got_repair.attempt, got_repair.usage) == (2, usage)
    assert (got_first.attempt, got_first.usage) == (1, None)


OLD_EXECUTIONS_TABLE = """
CREATE TABLE agent_executions (
    execution_id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL REFERENCES tasks(task_id),
    iteration_id INTEGER REFERENCES iterations(iteration_id), agent_role TEXT NOT NULL, execution_status TEXT NOT NULL,
    exit_code INTEGER, started_at TEXT NOT NULL, completed_at TEXT, output_reference TEXT,
    tier TEXT, model TEXT, effort TEXT, routing_reason TEXT, cost_usd REAL
);
"""


def test_a_database_from_before_token_tracking_is_upgraded_without_losing_rows(tmp_path):
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.executescript(OLD_EXECUTIONS_TABLE)
    old.execute("INSERT INTO agent_executions (task_id, agent_role, execution_status, started_at, cost_usd) "
                "VALUES ('t1', 'planner', 'succeeded', '2026-01-01T00:00:00+00:00', 0.5)")  # fmt: skip
    old.commit()
    old.close()
    store = Store(path)  # opening runs the migration
    store.create_task(make_task())
    [row] = store.list_executions("t1")
    assert (row.cost_usd, row.usage, row.attempt) == (0.5, None, 1)  # an old row reads as "first attempt, no token data"
    store.update_execution(row.execution_id, usage=Usage(models={"m": ModelTokens(input=7)}))
    assert store.list_executions("t1")[0].usage.models["m"].input == 7
    store.close()
    Store(path).close()  # running the migration again is harmless


def test_duplicate_iteration_number_is_rejected(store: Store):
    store.create_task(make_task())
    store.create_iteration(Iteration(task_id="t1", iteration_number=1))
    with pytest.raises(Exception, match="UNIQUE"):
        store.create_iteration(Iteration(task_id="t1", iteration_number=1))


def test_list_tasks_filters_and_orders_newest_first(store: Store):
    for i in range(3):
        store.create_task(make_task(f"t{i}"))
    store.transition("t1", S.PLANNING)
    assert [t.task_id for t in store.list_tasks()] == ["t2", "t1", "t0"]
    assert [t.task_id for t in store.list_tasks([S.PLANNING])] == ["t1"]
    assert len(store.list_tasks(limit=2)) == 2


def test_two_connections_can_write_the_same_project_db(store: Store, project):
    other = Store(project.db_path)
    try:
        store.create_task(make_task("a"))
        other.create_task(make_task("b"))
        assert {t.task_id for t in store.list_tasks()} == {"a", "b"}
    finally:
        other.close()
