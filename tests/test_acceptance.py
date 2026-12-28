"""The ten Stage A acceptance scenarios, run end to end.

Real: git repo + worktrees, SQLite, check subprocesses, reports, state machine, loop controller.
Faked: only the AI engine (a scripted agent that really edits the worktree it is given).
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from conftest import run_git
from fakes import FakeExecutor, failure
from harness import (
    BAD, CRITERIA, GOOD, TASK, critical, implement, make_orchestrator, plan_step, review, run_all,
)  # fmt: skip
from auto_mate.errors import FailureClass, InvalidTransition, IsolationError
from auto_mate.models import AgentRole, ApprovalStatus, RunStatus, TaskStatus as S, Tier
from auto_mate.orchestrator import Orchestrator
from auto_mate.session import open_session


def task_dir(orch: Orchestrator, task_id: str) -> Path:
    return orch.session.project.task_dir(orch.cfg, task_id)


def go(orch: Orchestrator, **kw):
    task = orch.create_task(TASK, CRITERIA, **kw)
    return run_all(orch, task.task_id)


def untouched(repo: Path, head: str) -> bool:
    return run_git(repo, "rev-parse", "HEAD") == head and run_git(repo, "branch", "--show-current") == "main" \
        and run_git(repo, "status", "--porcelain") == ""  # fmt: skip


# ---------------------------------------------------------------------------
# 1. A task succeeds on the first iteration
# 10. A verified task waits for human approval
# ---------------------------------------------------------------------------


def test_01_and_10_first_iteration_success_stops_at_human_approval(home, git_repo):
    head = run_git(git_repo, "rev-parse", "HEAD")
    ex = FakeExecutor(plan_step(), implement(), review())
    orch = make_orchestrator(home, git_repo, ex)
    done = go(orch)

    # Verified, but NOT completed: the human gate is respected.
    assert done.status is S.AWAITING_APPROVAL and done.status is not S.COMPLETED
    assert done.approval_status is ApprovalStatus.PENDING and done.current_iteration == 1 and done.pid is not None
    assert ex.roles == ["planner", "implementer", "verifier"]

    # Isolation: the user's checkout and branch are untouched, work sits uncommitted in the task worktree.
    assert untouched(git_repo, head)
    wt = Path(done.worktree_path)
    assert (wt / "pkg" / "greet.py").exists() and "pkg/greet.py" in run_git(wt, "status", "--porcelain")
    assert run_git(wt, "branch", "--show-current") == f"auto-mate/{done.task_id}" and not (git_repo / "pkg" / "greet.py").exists()

    # Persisted state: every transition with a timestamp, executions with routing metadata.
    trail = [t.to_status for t in orch.store.transitions(done.task_id)]
    assert trail == [S.CREATED, S.PLANNING, S.AWAITING_PLAN_APPROVAL, S.IMPLEMENTING, S.VERIFYING, S.EVALUATING, S.AWAITING_APPROVAL]
    rows = orch.store.list_executions(done.task_id)
    assert [r.agent_role for r in rows] == [AgentRole.PLANNER, AgentRole.IMPLEMENTER, AgentRole.VERIFIER]
    assert all(r.tier and r.routing_reason and r.model == "fake-model" and r.execution_status is RunStatus.SUCCEEDED for r in rows)
    assert [r.tier for r in rows] == ["standard", "standard", "standard"]
    [it] = orch.store.list_iterations(done.task_id)
    assert (it.implementation_status, it.verification_status) == ("completed", "passed") and it.evaluation_score >= 80
    assert [v.status for v in orch.store.list_verifications(done.task_id)] == [RunStatus.SUCCEEDED]

    # Reports: the full directory layout from the spec.
    d = task_dir(orch, done.task_id)
    for rel in ("task.json", "plan.json", "investigation-v1.json", "investigation-v1.md", "final-report.md", "iterations/iteration-1/implementation.log",
                "iterations/iteration-1/verification.json", "iterations/iteration-1/evaluation.json"):  # fmt: skip
        assert (d / rel).exists(), rel
    report = (d / "final-report.md").read_text()
    assert done.plan_version == 1 and done.plan_approved_at is not None and len(done.plan_hash) == 64  # bound to what was approved
    for section in ("Original requirement", "Investigation and plan approval", "Implementation summary", "Files changed", "Iteration history",
                    "Tests executed", "Evaluation", "Critical findings", "Remaining limitations", "Human approval"):  # fmt: skip
        assert section in report
    assert "waiting for human approval" in report and "`pkg/greet.py`" in report and "Checks passed: 1" in report


def test_approval_completes_the_task_and_optionally_commits_only_to_the_task_branch(home, git_repo):
    head = run_git(git_repo, "rev-parse", "HEAD")
    orch = make_orchestrator(home, git_repo, FakeExecutor(plan_step(), implement(), review()))
    task = go(orch)

    approved = orch.approve(task.task_id, commit=True)
    assert approved.status is S.COMPLETED and approved.approval_status is ApprovalStatus.APPROVED
    assert approved.committed_sha and run_git(git_repo, "rev-parse", approved.branch) == approved.committed_sha
    assert run_git(git_repo, "rev-parse", "HEAD") == head and run_git(git_repo, "branch", "--show-current") == "main"
    assert "Auto-Mate-Task" in run_git(git_repo, "log", "-1", "--format=%B", approved.branch)
    assert "Approved by a human" in (task_dir(orch, task.task_id) / "final-report.md").read_text()
    with pytest.raises(InvalidTransition):
        orch.approve(task.task_id)  # terminal: cannot be approved twice


def test_approval_without_commit_leaves_changes_uncommitted_in_the_worktree(home, git_repo):
    orch = make_orchestrator(home, git_repo, FakeExecutor(plan_step(), implement(), review()))
    task = go(orch)
    approved = orch.approve(task.task_id)
    assert approved.status is S.COMPLETED and approved.committed_sha is None
    assert "pkg/greet.py" in run_git(Path(approved.worktree_path), "status", "--porcelain")


def test_rejection_cancels_without_touching_anything(home, git_repo):
    head = run_git(git_repo, "rev-parse", "HEAD")
    orch = make_orchestrator(home, git_repo, FakeExecutor(plan_step(), implement(), review()))
    task = go(orch)
    rejected = orch.reject(task.task_id, "not what I meant")
    assert rejected.status is S.CANCELLED and rejected.approval_status is ApprovalStatus.REJECTED
    assert untouched(git_repo, head) and "not what I meant" in rejected.failure_reason


# ---------------------------------------------------------------------------
# 2. Fails verification, succeeds on the second iteration
# ---------------------------------------------------------------------------


def test_02_fails_verification_then_succeeds_on_second_iteration_with_actionable_feedback(home, git_repo):
    ex = FakeExecutor(plan_step(), implement(BAD), review(met=False, findings=[critical()]), implement(GOOD), review())
    orch = make_orchestrator(home, git_repo, ex)
    done = go(orch)

    assert done.status is S.AWAITING_APPROVAL and done.current_iteration == 2
    assert ex.roles == ["planner", "implementer", "verifier", "implementer", "verifier"]

    # Iteration 1 is preserved, with a failed verdict.
    first, second = orch.store.list_iterations(done.task_id)
    assert (first.verification_status, second.verification_status) == ("failed", "passed")
    d1 = task_dir(orch, done.task_id) / "iterations" / "iteration-1"
    assert '"recommendation": "iterate"' in (d1 / "evaluation.json").read_text()
    assert [t.to_status for t in orch.store.transitions(done.task_id)].count(S.ITERATING) == 1

    # The feedback the second implementer received is specific: exact failing test, file, expected/actual.
    prompt = ex.requests[3].prompt
    assert "tests/test_greet.py::test_greet" in prompt and "tests/test_greet.py" in prompt
    assert "Hello, Ada" in prompt and "greet(name) returns" in prompt and "do not weaken the test" in prompt
    assert "pkg/greet.py" in prompt and "return f'Hello, {name}'" in prompt  # from the verifier's finding

    # Routing escalated one tier after the failure; the verifier stayed at least as strong as the implementer.
    impl = [e for e in orch.store.list_executions(done.task_id) if e.agent_role is AgentRole.IMPLEMENTER]
    assert [e.tier for e in impl] == ["standard", "deep"] and "escalated" in impl[1].routing_reason
    ver = [e for e in orch.store.list_executions(done.task_id) if e.agent_role is AgentRole.VERIFIER]
    assert [e.tier for e in ver] == ["standard", "deep"]

    # Earlier good work is kept: the test file written in iteration 1 is still there.
    assert (Path(done.worktree_path) / "tests" / "test_greet.py").exists()


# ---------------------------------------------------------------------------
# 3. Fails all five iterations and stops
# ---------------------------------------------------------------------------


def test_03_fails_all_five_iterations_and_stops_without_further_retries(home, git_repo):
    ex = FakeExecutor(plan_step(), *[s for _ in range(5) for s in (implement(BAD), review(met=False, findings=[critical()]))])
    orch = make_orchestrator(home, git_repo, ex)
    done = go(orch)

    assert done.status is S.FAILED and done.failure_class == FailureClass.VERIFICATION.value
    assert "maximum iterations (5)" in done.failure_reason and done.current_iteration == 5
    assert len(orch.store.list_iterations(done.task_id)) == 5 and len(ex.requests) == 11 and not ex.steps
    assert done.final_result.failed_gates and done.final_result.iterations == 5

    tiers = [Tier(e.tier) for e in orch.store.list_executions(done.task_id) if e.agent_role is AgentRole.IMPLEMENTER]
    order = list(Tier)
    assert [order.index(t) for t in tiers] == sorted(order.index(t) for t in tiers) and tiers[-1] is Tier.DEEP
    with pytest.raises(InvalidTransition, match="not resumable"):
        orch.inspect_for_resume(done.task_id)
    assert "FAILED" in (task_dir(orch, done.task_id) / "final-report.md").read_text()


def test_the_maximum_is_configurable_per_task(home, git_repo):
    ex = FakeExecutor(plan_step(), implement(BAD), review(met=False, findings=[critical()]))
    done = go(make_orchestrator(home, git_repo, ex), max_iterations=1)
    assert done.status is S.FAILED and len(ex.requests) == 3 and "maximum iterations (1)" in done.failure_reason


# ---------------------------------------------------------------------------
# 4. Claude Code exits with an error
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("script", "expected_roles"),
    [
        ([failure(FailureClass.AGENT_EXECUTION, "claude exited 1")], ["planner"]),
        ([plan_step(), failure(FailureClass.AGENT_EXECUTION, "claude exited 1")], ["planner", "implementer"]),
        ([plan_step(), implement(), failure(FailureClass.AGENT_EXECUTION, "claude exited 1")], ["planner", "implementer", "verifier"]),
    ],
)
def test_04_agent_errors_stop_the_task_without_blind_retries(home, git_repo, script, expected_roles):
    ex = FakeExecutor(*script)
    orch = make_orchestrator(home, git_repo, ex)
    done = go(orch)
    assert done.status is S.FAILED and done.failure_class == FailureClass.AGENT_EXECUTION.value
    assert "claude exited 1" in done.failure_reason and ex.roles == expected_roles  # exactly one attempt each
    last = orch.store.list_executions(done.task_id)[-1]
    assert last.execution_status is RunStatus.FAILED and last.exit_code == 1 and last.completed_at is not None


def test_04_usage_limit_and_agent_timeout_are_distinct_non_retried_failures(home, git_repo):
    limit = go(make_orchestrator(home, git_repo, FakeExecutor(failure(FailureClass.USAGE_LIMIT, "resets at 5pm"))))
    assert limit.status is S.FAILED and limit.failure_class == "usage_limit"
    slow = go(make_orchestrator(home, git_repo, FakeExecutor(plan_step(), failure(FailureClass.TIMEOUT, "exceeded 1800s timeout"))))
    assert slow.status is S.FAILED and slow.failure_class == "timeout"


# ---------------------------------------------------------------------------
# 5. A verification command times out
# ---------------------------------------------------------------------------


def test_05_verification_timeout_fails_the_task_but_keeps_the_evidence(home, git_repo):
    hang = {"name": "tests", "kind": "test", "command": [sys.executable, "-c", "import time; time.sleep(60)"], "timeout_seconds": 1}
    ex = FakeExecutor(plan_step(), implement(), review())
    orch = make_orchestrator(home, git_repo, ex, verification={"checks": [hang]})
    done = go(orch)

    assert done.status is S.FAILED and done.failure_class == FailureClass.TIMEOUT.value
    assert "timed out" in done.failure_reason and ex.roles == ["planner", "implementer"]  # no verifier, no retry
    [it] = orch.store.list_iterations(done.task_id)
    assert it.verification_status == "timeout" and it.completed_at is not None
    assert [v.status for v in orch.store.list_verifications(done.task_id)] == [RunStatus.TIMED_OUT]
    evidence = (task_dir(orch, done.task_id) / "iterations" / "iteration-1" / "verification.json").read_text()
    assert "timed_out" in evidence
    assert orch.inspect_for_resume(done.task_id).interrupted_phase is S.VERIFYING  # a human may resume after raising the timeout


# ---------------------------------------------------------------------------
# 6. The repository contains pre-existing uncommitted changes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("dirt", ["modified", "untracked"])
def test_06_uncommitted_user_changes_are_never_touched_and_stop_the_task_before_it_starts(home, git_repo, dirt):
    if dirt == "modified":
        (git_repo / "README.md").write_text("# my unsaved edit\n")
    else:
        (git_repo / "scratch.txt").write_text("wip\n")
    before = run_git(git_repo, "status", "--porcelain")
    orch = make_orchestrator(home, git_repo, FakeExecutor())
    with pytest.raises(IsolationError, match="uncommitted changes"):
        orch.create_task(TASK, CRITERIA)
    assert run_git(git_repo, "status", "--porcelain") == before  # the user's work is exactly as they left it
    assert orch.store.list_tasks() == [] and run_git(git_repo, "branch", "--list", "auto-mate/*") == ""
    assert not orch.session.project.worktree_root(orch.cfg).exists() or not any(orch.session.project.worktree_root(orch.cfg).iterdir())


# ---------------------------------------------------------------------------
# 7. An invalid repository path is provided
# ---------------------------------------------------------------------------


def test_07_invalid_repository_paths_fail_with_actionable_errors(home, tmp_path):
    with pytest.raises(IsolationError, match="does not exist"):
        open_session(home, tmp_path / "missing")
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(IsolationError, match="git init"):
        open_session(home, plain)
    assert home.projects() == []  # nothing was registered for a path that was never a repository


# ---------------------------------------------------------------------------
# 8. A task is interrupted and later inspected
# ---------------------------------------------------------------------------


def test_08_ctrl_c_interrupts_cleanly_and_resume_inspects_before_restarting(home, git_repo):
    ex = FakeExecutor(plan_step(), KeyboardInterrupt())
    orch = make_orchestrator(home, git_repo, ex)
    task = orch.create_task(TASK, CRITERIA)
    with pytest.raises(KeyboardInterrupt):
        run_all(orch, task.task_id)

    interrupted = orch.store.get_task(task.task_id)
    assert interrupted.status is S.FAILED and interrupted.failure_class == FailureClass.INTERRUPTED.value
    assert [e.execution_status for e in orch.store.list_executions(task.task_id)] == [RunStatus.SUCCEEDED, RunStatus.INTERRUPTED]
    assert "final-report.md" in [p.name for p in task_dir(orch, task.task_id).iterdir()]

    # Later, a human inspects: nothing restarted on its own.
    info = orch.inspect_for_resume(task.task_id)
    assert info.interrupted_phase is S.IMPLEMENTING and info.iteration == 1 and not info.git.has_changes
    assert [e.execution_status for e in info.recent_executions][-1] is RunStatus.INTERRUPTED
    assert len(ex.requests) == 2

    # Explicit recovery: planning is not repeated, the implementer is told its predecessor was interrupted.
    ex2 = FakeExecutor(implement(), review())
    resumed = Orchestrator(orch.session, ex2).resume(task.task_id)
    assert resumed.status is S.AWAITING_APPROVAL and resumed.current_iteration == 1 and resumed.failure_reason is None
    assert ex2.roles == ["implementer", "verifier"] and "interrupted" in ex2.requests[0].prompt
    assert [t.to_status for t in orch.store.transitions(task.task_id)].count(S.IMPLEMENTING) == 2
    assert len(orch.store.list_iterations(task.task_id)) == 1


def test_08_a_killed_process_is_detected_as_interrupted_and_never_auto_restarted(home, git_repo):
    ex = FakeExecutor()
    orch = make_orchestrator(home, git_repo, ex)
    task = orch.create_task(TASK, CRITERIA)
    # Simulate SIGKILL mid-implementation: active state, RUNNING execution row, and no process holding the task lock.
    for state in (S.PLANNING, S.AWAITING_PLAN_APPROVAL, S.IMPLEMENTING):  # the only legal route into implementation
        orch.store.transition(task.task_id, state)
    from auto_mate.models import AgentExecution
    orch.store.create_execution(AgentExecution(task_id=task.task_id, agent_role=AgentRole.IMPLEMENTER))

    [recovered] = orch.recover_interrupted()
    assert recovered.status is S.FAILED and recovered.failure_class == "interrupted" and "no live process" in recovered.failure_reason
    assert orch.store.list_executions(task.task_id)[0].execution_status is RunStatus.INTERRUPTED
    assert ex.requests == [] and orch.recover_interrupted() == []
    assert orch.inspect_for_resume(task.task_id).interrupted_phase is S.IMPLEMENTING


def test_resume_refuses_non_failed_tasks_and_missing_worktrees(home, git_repo):
    orch = make_orchestrator(home, git_repo, FakeExecutor(plan_step(), implement(), review()))
    task = go(orch)
    with pytest.raises(InvalidTransition, match="only a FAILED task"):
        orch.inspect_for_resume(task.task_id)

    orch2 = make_orchestrator(home, git_repo, FakeExecutor(failure(FailureClass.USAGE_LIMIT, "limit")))
    failed = go(orch2)
    orch2.clean(failed.task_id, force=True)
    with pytest.raises(IsolationError, match="worktree .* is gone"):
        orch2.inspect_for_resume(failed.task_id)


# ---------------------------------------------------------------------------
# 9. A mandatory quality gate fails despite a high evaluation score
# ---------------------------------------------------------------------------


def test_09_failed_mandatory_gate_blocks_approval_even_with_a_high_score(home, git_repo):
    passing_extras = [{"name": f"lint{i}", "kind": "lint", "command": [sys.executable, "-c", "pass"], "required": False} for i in range(4)]
    from harness import CHECK
    ex = FakeExecutor(plan_step(), implement(BAD), review(met=True, score=100))  # a sloppy verifier: claims everything is fine
    orch = make_orchestrator(home, git_repo, ex, verification={"checks": [CHECK, *passing_extras]})
    done = go(orch, max_iterations=1)

    ev = (task_dir(orch, done.task_id) / "iterations" / "iteration-1" / "evaluation.json").read_text()
    [it] = orch.store.list_iterations(done.task_id)
    assert it.evaluation_score >= 80  # the score alone would have passed
    assert '"recommendation": "iterate"' in ev and '"all_required_checks_pass"' in ev
    assert done.status is S.FAILED and done.status is not S.AWAITING_APPROVAL
    assert "all_required_checks_pass" in done.failure_reason and done.approval_status is ApprovalStatus.NOT_REQUIRED_YET
