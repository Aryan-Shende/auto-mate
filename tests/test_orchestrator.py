"""Orchestrator behaviour beyond the ten acceptance scenarios."""

from __future__ import annotations

import os
import signal
import time
from pathlib import Path

import pytest

from conftest import run_git
from fakes import FakeExecutor, result
from harness import CRITERIA, INVESTIGATION, PLAN, REPORT, TASK, implement, make_orchestrator, make_session, plan_step, review, run_all
from auto_mate.context import render_context
from auto_mate.errors import ConfigError, FailureClass, InvalidTransition, IsolationError, AutoMateError
from auto_mate.locks import FileLock
from auto_mate.models import RunStatus, TaskStatus as S
from auto_mate.orchestrator import Orchestrator


def td(orch: Orchestrator, task_id: str) -> Path:
    return orch.session.project.task_dir(orch.cfg, task_id)


# ------------------------------------------------------- acceptance criteria


def test_planner_proposed_criteria_become_binding_only_when_the_human_approves_the_plan(home, git_repo):
    ex = FakeExecutor(plan_step(), implement(), review())
    orch = make_orchestrator(home, git_repo, ex)
    task = orch.create_task(TASK)  # no criteria given
    waiting = orch.run(task.task_id)
    assert waiting.status is S.AWAITING_PLAN_APPROVAL and waiting.acceptance_criteria == []  # proposed, not yet binding
    assert orch.proposal(task.task_id).plan.acceptance_criteria == CRITERIA and ex.roles == ["planner"]
    done = orch.approve_plan(task.task_id)
    assert done.status is S.AWAITING_APPROVAL and done.acceptance_criteria == CRITERIA
    assert CRITERIA[0] in ex.requests[2].prompt  # the verifier judges the criteria the human approved


def test_rejecting_the_plan_cancels_before_any_implementation(home, git_repo):
    ex = FakeExecutor(plan_step())
    orch = make_orchestrator(home, git_repo, ex)
    waiting = orch.run(orch.create_task(TASK).task_id)
    done = orch.reject_plan(waiting.task_id, "not the approach I want")
    assert done.status is S.CANCELLED and "plan rejected by human: not the approach I want" in done.failure_reason
    assert ex.roles == ["planner"] and done.plan_approved_at is None  # no implementer ever ran
    orch.clean(done.task_id)


def test_user_supplied_criteria_override_the_planners_in_the_stored_plan(home, git_repo):
    reworded = {**INVESTIGATION, "plan": {**PLAN, "acceptance_criteria": ["something else"]}}
    orch = make_orchestrator(home, git_repo, FakeExecutor(result(reworded), implement(), review()))
    task = orch.create_task(TASK, CRITERIA)
    run_all(orch, task.task_id)
    assert '"something else"' not in (td(orch, task.task_id) / "plan.json").read_text()
    assert orch.store.get_task(task.task_id).acceptance_criteria == CRITERIA


# --------------------------------------------------------------- malformed


def test_malformed_implementer_reply_gets_a_repair_then_an_iteration_with_feedback(home, git_repo):
    ex = FakeExecutor(plan_step(), result({"nope": 1}), result(None, text="still not json"), implement(), review())
    orch = make_orchestrator(home, git_repo, ex)
    done = run_all(orch, orch.create_task(TASK, CRITERIA).task_id)
    assert done.status is S.AWAITING_APPROVAL and done.current_iteration == 2
    first, _ = orch.store.list_iterations(done.task_id)
    assert (first.implementation_status, first.verification_status) == ("malformed_output", "skipped")
    assert ex.roles == ["planner", "implementer", "implementer", "implementer", "verifier"]  # original, one repair, next iteration
    assert "not valid output" in ex.requests[3].prompt  # iteration 2's implementer was told why the first reply failed
    assert [t.to_status for t in orch.store.transitions(done.task_id)][3:6] == [S.IMPLEMENTING, S.ITERATING, S.IMPLEMENTING]


def test_malformed_verifier_reply_stops_as_agent_failure_and_keeps_the_check_results(home, git_repo):
    ex = FakeExecutor(plan_step(), implement(), result({"x": 1}), result(None, text="nope"))
    orch = make_orchestrator(home, git_repo, ex)
    done = run_all(orch, orch.create_task(TASK, CRITERIA).task_id)
    assert done.status is S.FAILED and done.failure_class == FailureClass.AGENT_EXECUTION.value and "verifier returned malformed" in done.failure_reason
    ver = (td(orch, done.task_id) / "iterations" / "iteration-1" / "verification.json").read_text()
    assert '"checks"' in ver and "review_error" in ver and "succeeded" in ver


# ------------------------------------------------------------- cancellation


def test_cancelling_an_idle_task_is_immediate_and_final(home, git_repo):
    orch = make_orchestrator(home, git_repo, FakeExecutor())
    task = orch.create_task(TASK, CRITERIA)
    assert orch.cancel(task.task_id).status is S.CANCELLED
    with pytest.raises(InvalidTransition, match="already finished"):
        orch.cancel(task.task_id)
    with pytest.raises(InvalidTransition):
        orch.run(task.task_id)


def test_sigterm_cancels_a_running_task_cleanly(home, git_repo):
    """What `auto-mate cancel` does to a task running in another terminal."""

    def get_cancelled(request):
        os.kill(os.getpid(), signal.SIGTERM)
        time.sleep(5)  # never reached: the handler raises Cancelled
        return result(REPORT)

    ex = FakeExecutor(plan_step(), get_cancelled)
    orch = make_orchestrator(home, git_repo, ex)
    task = orch.create_task(TASK, CRITERIA)
    done = run_all(orch, task.task_id)
    assert done.status is S.CANCELLED and done.failure_class == FailureClass.USER_CANCELLATION.value
    assert orch.store.list_executions(task.task_id)[-1].execution_status is RunStatus.INTERRUPTED
    assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL  # handler restored


# -------------------------------------------------------------- concurrency


def test_concurrent_task_limit_is_enforced_and_leaves_the_task_runnable(home, git_repo):
    orch = make_orchestrator(home, git_repo, FakeExecutor(plan_step(), implement(), review()), loop={"max_concurrent_tasks": 1})
    task = orch.create_task(TASK, CRITERIA)
    other = FileLock(home.locks_dir / "other-project__other-task.lock")
    assert other.acquire()
    try:
        with pytest.raises(ConfigError, match="max_concurrent_tasks is 1"):
            orch.run(task.task_id)
        assert orch.store.get_task(task.task_id).status is S.CREATED
    finally:
        other.release()
    assert run_all(orch, task.task_id).status is S.AWAITING_APPROVAL  # same task runs once there is room


def test_a_task_cannot_run_twice_at_once(home, git_repo):
    orch = make_orchestrator(home, git_repo, FakeExecutor())
    task = orch.create_task(TASK, CRITERIA)
    held = FileLock(home.task_lock_path(orch.session.project, task.task_id))
    assert held.acquire()
    try:
        with pytest.raises(AutoMateError, match="already running"):
            orch.run(task.task_id)
    finally:
        held.release()


def test_two_tasks_in_one_project_get_separate_worktrees_and_branches(home, git_repo):
    orch = make_orchestrator(home, git_repo, FakeExecutor(plan_step(), implement(), review(), plan_step(), implement("def greet(n):\n    return f'Hello, {n}'  # v2\n"), review()))
    a = run_all(orch, orch.create_task(TASK, CRITERIA).task_id)
    b = run_all(orch, orch.create_task(TASK, CRITERIA).task_id)
    assert a.worktree_path != b.worktree_path and a.branch != b.branch
    assert "# v2" in (Path(b.worktree_path) / "pkg" / "greet.py").read_text() and "# v2" not in (Path(a.worktree_path) / "pkg" / "greet.py").read_text()


# ----------------------------------------------------------------- cleaning


def test_clean_requires_a_finished_task_and_protects_committed_work(home, git_repo):
    orch = make_orchestrator(home, git_repo, FakeExecutor(plan_step(), implement(), review()))
    task = run_all(orch, orch.create_task(TASK, CRITERIA).task_id)
    with pytest.raises(InvalidTransition, match="cancel it or let it finish"):
        orch.clean(task.task_id)
    orch.approve(task.task_id, commit=True)
    assert orch.clean(task.task_id) is False  # worktree removed, branch with the approved commit kept
    assert not Path(task.worktree_path).exists() and task.branch in run_git(git_repo, "branch", "--list")


def test_clean_refuses_uncommitted_work_without_force(home, git_repo):
    orch = make_orchestrator(home, git_repo, FakeExecutor(plan_step(), implement(), review()))
    task = run_all(orch, orch.create_task(TASK, CRITERIA).task_id)
    orch.reject(task.task_id, "no")
    with pytest.raises(IsolationError, match="uncommitted changes"):
        orch.clean(task.task_id)
    assert Path(task.worktree_path, "pkg", "greet.py").exists()
    assert orch.clean(task.task_id, force=True) is True and not Path(task.worktree_path).exists()


# ------------------------------------------------------- pins and policy


def test_model_and_effort_pins_reach_every_invocation(home, git_repo):
    ex = FakeExecutor(plan_step(), implement(), review())
    orch = make_orchestrator(home, git_repo, ex)
    run_all(orch, orch.create_task(TASK, CRITERIA, pinned_model="opus", pinned_effort="max").task_id)
    assert {(r.model_override, r.effort.value) for r in ex.requests} == {("opus", "max")}


def test_pins_outside_policy_are_rejected_before_anything_is_created(home, git_repo):
    orch = make_orchestrator(home, git_repo, FakeExecutor(), routing={"allowed_models": ["haiku", "sonnet", "opus"]})
    with pytest.raises(ConfigError, match="allowed_models"):
        orch.create_task(TASK, CRITERIA, pinned_model="mystery")
    with pytest.raises(ConfigError, match="--effort must be"):
        orch.create_task(TASK, CRITERIA, pinned_effort="turbo")
    assert orch.store.list_tasks() == []


def test_invalid_task_input_is_a_clear_error_and_leaves_no_worktree(home, git_repo):
    orch = make_orchestrator(home, git_repo, FakeExecutor())
    with pytest.raises(ConfigError, match="at least 10 characters"):
        orch.create_task("fix", CRITERIA)
    with pytest.raises(ConfigError, match="unique"):
        orch.create_task(TASK, ["same", "same"])
    assert run_git(git_repo, "branch", "--list", "auto-mate/*") == "" and orch.store.list_tasks() == []


def test_unconfigured_verification_is_refused_before_starting(home, git_repo):
    from auto_mate.session import open_session
    from auto_mate.orchestrator import Orchestrator
    project = home.project(git_repo)
    project.ensure()
    orch = Orchestrator(open_session(home, git_repo), FakeExecutor())
    with pytest.raises(ConfigError, match="no required 'test' check"):
        orch.create_task(TASK, CRITERIA)


def test_only_the_current_repo_config_file_name_is_honoured_and_the_old_one_fails_safe(home, git_repo):
    from auto_mate.session import open_session
    check = "verification:\n  checks:\n    - {name: tests, kind: test, command: [pytest, -q]}\n"
    (git_repo / ".loop-engineering.yaml").write_text(check)  # the pre-rename file name
    run_git(git_repo, "add", "-A")
    run_git(git_repo, "commit", "-q", "-m", "config under the old name")
    with pytest.raises(ConfigError, match="no required 'test' check"):  # ignored, so nothing runs without configured checks
        Orchestrator(open_session(home, git_repo), FakeExecutor()).create_task(TASK, CRITERIA)
    (git_repo / ".auto-mate.yaml").write_text(check)
    run_git(git_repo, "add", "-A")
    run_git(git_repo, "commit", "-q", "-m", "config under the current name")
    assert Orchestrator(open_session(home, git_repo), FakeExecutor()).create_task(TASK, CRITERIA).task_id


def test_task_budget_exhaustion_stops_the_loop(home, git_repo):
    ex = FakeExecutor(result(__import__("harness").PLAN, cost=30.0), implement())
    orch = make_orchestrator(home, git_repo, ex)
    done = run_all(orch, orch.create_task(TASK, CRITERIA).task_id)
    assert done.status is S.FAILED and "used up" in done.failure_reason and ex.roles == ["planner"]


# ------------------------------------------------------------------ secrets


def test_secrets_in_agent_output_never_reach_reports_or_the_database(home, git_repo):
    leak = "sk-ant-api03-SUPERSECRETVALUE1234567890"
    leaky = lambda req: (implement()(req), result({**REPORT, "summary": f"Used ANTHROPIC_API_KEY={leak} and token {leak}"}))[1]  # noqa: E731
    orch = make_orchestrator(home, git_repo, FakeExecutor(plan_step(), leaky, review()))
    done = run_all(orch, orch.create_task(TASK, CRITERIA).task_id)
    for path in td(orch, done.task_id).rglob("*"):
        if path.is_file():
            assert "SUPERSECRETVALUE" not in path.read_text(), path


# --------------------------------------------- per-project context isolation


def test_projects_keep_completely_separate_state_and_context(home, git_repo, tmp_path):
    other = tmp_path / "other-repo"
    (other / "pkg").mkdir(parents=True)
    (other / "pkg" / "__init__.py").write_text("")
    run_git(tmp_path, "init", "-q", "-b", "main", str(other))
    run_git(other, "config", "user.email", "t@example.com")
    run_git(other, "config", "user.name", "T")
    (other / "README.md").write_text("x")
    run_git(other, "add", "-A")
    run_git(other, "commit", "-q", "-m", "init")

    a = make_orchestrator(home, git_repo, FakeExecutor(plan_step(), implement(), review()))
    task_a = run_all(a, a.create_task("Add greeting support to project A", CRITERIA).task_id)
    a.approve(task_a.task_id)
    a.session.project.notes_path.write_text("Project A uses tabs.")

    b_session = make_session(home, other)
    assert a.session.project.dir != b_session.project.dir and a.session.project.db_path != b_session.project.db_path
    assert b_session.store.list_tasks() == []
    context_b = render_context(b_session.project, b_session.cfg.context, b_session.store.list_tasks())
    assert "project A" not in context_b and "tabs" not in context_b
    context_a = render_context(a.session.project, a.cfg.context, a.store.list_tasks())
    assert "Project A uses tabs." in context_a and task_a.task_id in context_a
    assert {p.slug for p in home.projects()} == {a.session.project.slug, b_session.project.slug}
