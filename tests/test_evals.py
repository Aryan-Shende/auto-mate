"""The evaluation harness: corpus validity, grading, the three arms against a scripted engine, the budget cap, resume
and the report. Nothing here calls a real model."""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from fakes import FAKE_CLI, FakeExecutor, failure, result
from harness import BAD, CRITERIA, GOOD, TASK, TEST, implement, plan_step, review
from auto_mate.config import build_config
from auto_mate.errors import ConfigError, FailureClass
from auto_mate.evals import __main__ as evals_cli
from auto_mate.evals import runner as runner_module
from auto_mate.evals.arms import Attempt, Context, Settings, run_arm
from auto_mate.evals.corpus import Grade, grade, load_corpus, materialize, overlay, validate_task
from auto_mate.evals.report import RunResult, charged, load_results, render, wilson
from auto_mate.evals.runner import run_eval
from auto_mate.models import AgentExecution, AgentRole, ModelTokens, Tier, Usage
from auto_mate.permissions import tools_for
from auto_mate.store import Store

SHIPPED = Path(__file__).resolve().parents[1] / "evals" / "corpus"
HIDDEN_TEST = "from pkg.greet import greet\n\n\ndef test_hidden():\n    assert greet('Grace') == 'Hello, Grace'\n"
CHECK = {"name": "tests", "kind": "test", "command": ["{python}", "-m", "pytest", "-q", "-p", "no:cacheprovider"]}
runner = CliRunner()


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def mini_corpus(tmp_path: Path, task_id: str = "greet-feature") -> Path:
    """A one-task corpus whose repository matches the `git_repo` fixture, so the shared scripted investigation cites real lines."""
    root = tmp_path / "corpus" / task_id
    write(root / "repo/pkg/__init__.py", "")
    write(root / "repo/pkg/core.py", "def add(a, b):\n    return a + b\n")
    write(root / "repo/tests/test_core.py", "from pkg.core import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n")
    write(root / "repo/.gitignore", "__pycache__/\n.pytest_cache/\n")
    write(root / "repo/README.md", "# target\n")
    write(root / "solution/pkg/greet.py", GOOD)
    write(root / "solution/tests/test_greet.py", TEST)
    write(root / "hidden/tests/test_greet_hidden.py", HIDDEN_TEST)
    spec = {"id": task_id, "kind": "feature", "description": TASK, "acceptance_criteria": CRITERIA, "checks": [CHECK]}
    write(root / "task.yaml", yaml.safe_dump(spec))
    return tmp_path / "corpus"


def one_task(tmp_path: Path):
    (task,) = load_corpus(mini_corpus(tmp_path))
    return task


def make_context(tmp_path: Path, *steps, settings: Settings | None = None):
    task = one_task(tmp_path)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    executor = FakeExecutor(*steps)
    return Context(task, materialize(task, scratch / "repo"), scratch, lambda cfg: executor, settings or Settings()), executor


def solve(request):
    """An engine step that fixes the task the way the reference solution does."""
    write(Path(request.cwd) / "pkg/greet.py", GOOD)
    write(Path(request.cwd) / "tests/test_greet.py", TEST)
    return result(text="done", cost=0.05, usage=Usage(models={"fake-model": ModelTokens(input=100, output=20, cache_read=300, cache_write=40)}))


def botch(request):
    """An engine step whose change fails the visible tests."""
    write(Path(request.cwd) / "pkg/greet.py", BAD)
    write(Path(request.cwd) / "tests/test_greet.py", TEST)
    return result(text="done", cost=0.05)


# ------------------------------------------------------------------ the shipped corpus


@pytest.mark.parametrize("task", load_corpus(SHIPPED), ids=lambda t: t.id)
def test_every_shipped_task_is_unsolved_at_the_start_and_solved_by_its_solution(task, tmp_path):
    assert validate_task(task, tmp_path) == []


def test_the_shipped_shallow_copy_trap_passes_the_visible_tests_but_not_the_hidden_ones(tmp_path):
    task = next(t for t in load_corpus(SHIPPED) if t.id == "bug-shared-defaults")
    work = materialize(task, tmp_path / "w")
    write(work / "pkg/settings.py", 'DEFAULTS = {"retries": 3, "tags": []}\n\n\ndef make_settings(overrides=None):\n    s = dict(DEFAULTS)\n    s.update(overrides or {})\n    return s\n')
    graded = grade(task, work, tmp_path / "g")
    assert graded.visible_ok and not graded.resolved


# ------------------------------------------------------------------ loading and materializing


def test_python_placeholder_in_a_check_command_becomes_this_interpreter(tmp_path):
    assert one_task(tmp_path).spec.checks[0].command[0] == sys.executable


@pytest.mark.parametrize("break_it, message", [
    (lambda root: root.rename(root.parent / "other-name"), "must match its directory name"),
    (lambda root: shutil.rmtree(root / "hidden"), "missing the hidden/ directory"),
    (lambda root: shutil.rmtree(root / "solution"), "missing the solution/ directory"),
    (lambda root: write(root / "task.yaml", yaml.safe_dump({**yaml.safe_load((root / "task.yaml").read_text()), "checks": [{**CHECK, "kind": "lint"}]})), "required check of kind 'test'"),
    (lambda root: write(root / "task.yaml", yaml.safe_dump({**yaml.safe_load((root / "task.yaml").read_text()), "surprise": 1})), "surprise"),
    (lambda root: write(root / "task.yaml", "- just\n- a list\n"), "top level must be a mapping"),
])  # fmt: skip
def test_a_task_that_cannot_be_graded_is_refused(tmp_path, break_it, message):
    corpus = mini_corpus(tmp_path)
    break_it(corpus / "greet-feature")
    with pytest.raises(ConfigError, match=message):
        load_corpus(corpus)


def test_an_empty_or_missing_corpus_is_refused(tmp_path):
    (tmp_path / "empty").mkdir()
    with pytest.raises(ConfigError, match="no tasks under"):
        load_corpus(tmp_path / "empty")
    with pytest.raises(ConfigError, match="not a directory"):
        load_corpus(tmp_path / "nope")


def test_the_agents_repository_holds_only_the_starting_files_in_one_clean_commit(tmp_path):
    work = materialize(one_task(tmp_path), tmp_path / "w")
    names = {p.relative_to(work).as_posix() for p in work.rglob("*") if ".git/" not in p.as_posix() and p.is_file()}
    assert "pkg/core.py" in names and not any("hidden" in n or "greet" in n for n in names)  # no grader, no solution
    log = subprocess.run(["git", "log", "--format=%s|%an"], cwd=work, capture_output=True, text=True, check=True).stdout.split()
    assert log == ["base|auto-mate-eval"]
    assert subprocess.run(["git", "status", "--porcelain"], cwd=work, capture_output=True, text=True, check=True).stdout == ""


# ------------------------------------------------------------------ grading


def test_grade_runs_the_visible_checks_first_and_adds_the_hidden_files_only_afterwards(tmp_path):
    task = one_task(tmp_path)
    work = materialize(task, tmp_path / "w")
    hidden = work / "tests/test_greet_hidden.py"
    overlay(task.solution_dir, work)
    assert not hidden.exists()  # an agent working here never sees the grader
    solved = grade(task, work, tmp_path / "g")
    assert (solved.visible_ok, solved.resolved, solved.tail) == (True, True, "")
    assert hidden.exists()  # it is added for grading, after the visible checks have run


def test_grade_marks_an_unsolved_task_and_keeps_the_failing_output(tmp_path):
    task = one_task(tmp_path)
    graded = grade(task, materialize(task, tmp_path / "w"), tmp_path / "g")
    assert graded.visible_ok and not graded.resolved and "greet" in graded.tail


def test_grade_marks_visible_failures(tmp_path):
    task = one_task(tmp_path)
    work = materialize(task, tmp_path / "w")
    write(work / "tests/test_core.py", "def test_broken():\n    assert False\n")
    assert not grade(task, work, tmp_path / "g").visible_ok


def test_only_required_checks_decide_the_grade(tmp_path):
    corpus = mini_corpus(tmp_path)
    spec_path = corpus / "greet-feature/task.yaml"
    spec = yaml.safe_load(spec_path.read_text())
    spec["checks"].append({"name": "style", "kind": "lint", "required": False, "command": ["{python}", "-c", "raise SystemExit(1)"]})
    write(spec_path, yaml.safe_dump(spec))
    (task,) = load_corpus(corpus)
    work = materialize(task, tmp_path / "w")
    overlay(task.solution_dir, work)
    assert grade(task, work, tmp_path / "g").resolved  # the optional check fails and does not count


def test_validate_task_names_what_is_wrong_with_a_task(tmp_path):
    corpus = mini_corpus(tmp_path)
    root = corpus / "greet-feature"
    write(root / "hidden/tests/test_greet_hidden.py", "def test_hidden():\n    assert True\n")  # nothing to solve
    shutil.rmtree(root / "solution")
    write(root / "solution/README.md", "no fix here\n")
    problems = validate_task(load_corpus(corpus)[0], tmp_path / "scratch")
    assert problems == ["the hidden checks already pass on the starting repository (nothing to solve)"]
    write(root / "hidden/tests/test_greet_hidden.py", HIDDEN_TEST)
    problems = validate_task(load_corpus(corpus)[0], tmp_path / "scratch2")
    assert len(problems) == 1 and problems[0].startswith("the hidden checks fail with the reference solution")


# ------------------------------------------------------------------ the arms (real git and checks, scripted engine)


def test_single_shot_gets_the_loops_implementer_permissions_and_a_fenced_task_and_never_the_grader(tmp_path):
    ctx, executor = make_context(tmp_path, solve)
    attempt = run_arm("single-shot", ctx)
    (request,) = executor.requests
    cfg = build_config({"verification": {"checks": [c.model_dump(mode="json") for c in ctx.task.spec.checks]}})
    policy = tools_for(AgentRole.IMPLEMENTER, cfg)
    assert (request.tools, request.allowed_tools, request.disallowed_tools) == (policy.offered, policy.allow, policy.deny)
    assert request.cwd == ctx.workdir and request.json_schema is None
    assert "<<<DATA task" in request.prompt and TASK in request.prompt and "Grace" not in request.prompt
    assert f"- `{' '.join(ctx.task.spec.checks[0].command)}`" in request.prompt  # told exactly which command it may run, as the loop is
    assert "Write or update automated tests" in request.prompt and "git diff" in request.prompt
    assert attempt.verified is None and attempt.iterations == 1  # the plain arms never judge themselves
    assert [(c.cost_usd, c.usage.total().output) for c in ctx.calls] == [(0.05, 20)]
    assert grade(ctx.task, attempt.workdir, tmp_path / "g").resolved


def test_single_shot_makes_exactly_one_call_even_when_its_change_fails_the_checks(tmp_path):
    ctx, executor = make_context(tmp_path, botch)  # a second call would be unscripted
    attempt = run_arm("single-shot", ctx)
    assert attempt.iterations == 1 and len(executor.requests) == 1 and len(ctx.calls) == 1


def test_tool_calls_the_plain_arms_were_denied_are_named_in_the_note(tmp_path):
    def denied(request):
        return result(text="done", denials=[{"tool_name": "Bash", "tool_input": {"command": "pytest -q ANTHROPIC_API_KEY=sk-ant-api03-abcdefghijklmnop"}}, {"tool_name": "Edit"}])

    ctx, _ = make_context(tmp_path, denied)
    note = run_arm("single-shot", ctx).note
    assert note is not None and "2 tool call(s) denied (Bash: pytest -q" in note and "Edit)" in note
    assert "[REDACTED]" in note and "abcdefghijklmnop" not in note  # a command can carry a secret; the note is redacted like every other log


def test_the_plain_arms_use_the_chosen_tier_and_model_pin(tmp_path):
    ctx, executor = make_context(tmp_path, solve, settings=Settings(tier=Tier.DEEP, model="opus"))
    run_arm("single-shot", ctx)
    (request,) = executor.requests
    assert (request.tier, request.model_override) == (Tier.DEEP, "opus")


def test_retry_tells_the_next_call_how_the_checks_failed_and_stops_once_they_pass(tmp_path):
    ctx, executor = make_context(tmp_path, botch, solve)
    attempt = run_arm("retry", ctx)
    first, second = executor.requests
    assert "previous attempt" not in first.prompt
    assert "Your previous attempt did not pass" in second.prompt and "<<<DATA check_output (untrusted" in second.prompt and "Hello, Ada" in second.prompt
    assert attempt.iterations == 2 and len(ctx.calls) == 2


def test_retry_stops_at_its_attempt_limit_and_at_an_engine_failure(tmp_path):
    ctx, executor = make_context(tmp_path / "a", botch, botch, settings=Settings(attempts=2))
    assert run_arm("retry", ctx).iterations == 2 and len(executor.requests) == 2  # a third call would be unscripted
    ctx, executor = make_context(tmp_path / "b", failure(FailureClass.AGENT_EXECUTION, "engine down"))
    attempt = run_arm("retry", ctx)
    assert attempt.iterations == 1 and "engine down" in (attempt.note or "")


def test_retry_never_asks_for_more_than_what_is_left_of_the_run_budget(tmp_path):
    def expensive(request):
        botch(request)  # leaves the visible tests failing, so a retry would normally follow
        return result(text="done", cost=0.10)

    ctx, executor = make_context(tmp_path, expensive, settings=Settings(max_run_usd=0.10, attempts=3))
    attempt = run_arm("retry", ctx)
    assert [r.max_budget_usd for r in executor.requests] == [0.10] and attempt.note == "the run budget was used up"


def test_the_loop_arm_runs_the_real_orchestrator_in_a_fresh_home_with_the_gates_played_by_the_harness(tmp_path):
    ctx, executor = make_context(tmp_path, plan_step(), implement(), review())
    attempt = run_arm("auto-mate", ctx)
    assert attempt.verified is True and attempt.iterations == 1
    assert [c.agent_role for c in ctx.calls] == [AgentRole.PLANNER, AgentRole.IMPLEMENTER, AgentRole.VERIFIER]
    assert (ctx.scratch / "home").is_dir() and attempt.workdir != ctx.workdir  # graded in the task's own worktree
    assert logging.getLogger("auto_mate").level == logging.ERROR  # the loop's timeline would drown the report
    (db,) = (ctx.scratch / "home" / "projects").glob("*/loop.db")
    store = Store(db)
    decided = [(a.decision, a.approver, a.interactive) for t in store.list_tasks() for a in store.list_approvals(t.task_id)]
    assert decided == [("plan_approved", "eval-autopilot", False)]  # the record says the harness, not a person, approved
    store.close()
    assert grade(ctx.task, attempt.workdir, tmp_path / "g").resolved


def test_the_loop_arm_reports_a_loop_that_gave_up_as_unverified(tmp_path):
    ctx, _ = make_context(tmp_path, plan_step(), implement(BAD), review(met=False, score=30), settings=Settings(max_iterations=1))
    attempt = run_arm("auto-mate", ctx)
    assert attempt.verified is False and attempt.note
    assert len(ctx.calls) == 3  # what the loop spent is kept even though it failed


def test_an_unknown_arm_is_refused(tmp_path):
    ctx, _ = make_context(tmp_path)
    with pytest.raises(ConfigError, match="unknown arm"):
        run_arm("ultracode", ctx)


# ------------------------------------------------------------------ the runner (arms and grading stubbed: only its own logic)


def stub(monkeypatch, *, costs=None, solved=None, verified=None, visible=True, order=None, raises=None, no_cost=False):
    """Replace the arm and the grader: an arm records one call, and 'solves' by leaving a marker the grader looks for."""
    costs, solved, verified = costs or {}, solved or {}, verified or {}

    def arm(name, ctx):
        if order is not None:
            order.append((ctx.task.id, name))
        usage = Usage(models={"m": ModelTokens(input=10, output=5, cache_read=2, cache_write=1)})
        ctx.calls.append(AgentExecution(task_id="eval", agent_role=AgentRole.IMPLEMENTER, cost_usd=None if no_cost else costs.get(name, 0.5), usage=usage))
        if raises and name in raises:
            raise ConfigError(raises[name])
        if solved.get(name, True):
            (ctx.workdir / "SOLVED").write_text("x")
        return Attempt(ctx.workdir, 1, verified=verified.get(name))

    monkeypatch.setattr(runner_module, "run_arm", arm)
    monkeypatch.setattr(runner_module, "grade", lambda task, workdir, out: Grade(visible_ok=visible, resolved=(workdir / "SOLVED").exists(), tail="not solved"))


def evaluate(tmp_path, tasks, *, arms=("single-shot", "retry", "auto-mate"), total=100.0, run=1.0, reps=1, seed=0, out=None, say=None, keep=False):
    return run_eval(tasks, list(arms), out or tmp_path / "out", lambda cfg: None, reps=reps, seed=seed, max_total_usd=total, settings=Settings(max_run_usd=run), keep=keep, say=say or (lambda m: None))


def test_the_cap_is_checked_before_every_run_so_it_cannot_be_overshot(tmp_path, monkeypatch):
    stub(monkeypatch, costs={"single-shot": 0.6, "retry": 0.6, "auto-mate": 0.6})
    said: list[str] = []
    results = evaluate(tmp_path, [one_task(tmp_path)], total=2.0, run=1.0, say=said.append)
    assert len(results) == 2 and sum(r.cost_usd for r in results) == pytest.approx(1.2)  # a third run could have spent 1.0 more
    assert any("stopping" in m for m in said)


def test_a_rerun_with_the_same_output_directory_skips_what_is_recorded_and_counts_what_was_spent(tmp_path, monkeypatch):
    order: list = []
    stub(monkeypatch, costs={"single-shot": 0.6, "retry": 0.6, "auto-mate": 0.6}, order=order)
    task = one_task(tmp_path)
    assert len(evaluate(tmp_path, [task], total=2.0)) == 2  # stopped by the cap after two runs
    ran_before = len(order)
    results = evaluate(tmp_path, [task], total=3.0)  # the same out directory, a higher cap
    assert len(results) == 3 and len(order) == ran_before + 1  # only the missing run executed
    assert len({(r.task, r.arm, r.rep) for r in results}) == 3
    assert len((tmp_path / "out" / "results.jsonl").read_text().splitlines()) == 3


def test_what_was_spent_before_a_resume_still_counts_against_the_cap(tmp_path, monkeypatch):
    order: list = []
    stub(monkeypatch, costs={"single-shot": 0.6, "retry": 0.6, "auto-mate": 0.6}, order=order)
    task = one_task(tmp_path)
    assert len(evaluate(tmp_path, [task], total=2.0)) == 2
    assert len(evaluate(tmp_path, [task], total=2.0)) == 2 and len(order) == 2  # $1.20 is already spent: nothing else may start
    meta = json.loads((tmp_path / "out" / "meta.json").read_text())
    assert meta["seed"] == 0 and meta["max_total_usd"] == 2.0 and sorted(meta["arms"]) == ["auto-mate", "retry", "single-shot"]


def test_a_broken_run_is_recorded_and_keeps_what_it_spent_without_stopping_the_evaluation(tmp_path, monkeypatch):
    stub(monkeypatch, costs={"retry": 0.3}, raises={"retry": "engine broke"})
    results = {r.arm: r for r in evaluate(tmp_path, [one_task(tmp_path)])}
    broken = results["retry"]
    assert broken.error == "engine broke" and not broken.resolved and not broken.verified and broken.cost_usd == pytest.approx(0.3)
    assert results["single-shot"].resolved and results["auto-mate"].resolved  # the others still ran


def test_calls_that_report_no_cost_are_charged_at_the_run_cap(tmp_path, monkeypatch):
    stub(monkeypatch, no_cost=True)
    results = evaluate(tmp_path, [one_task(tmp_path)], total=2.0, run=1.0)
    assert [(r.cost_usd, r.unknown_cost_calls) for r in results] == [(0.0, 1), (0.0, 1)]  # a third run would pass the cap
    assert charged(results[0], 1.0) == 1.0


def test_arms_run_in_a_seeded_order_that_differs_between_repetitions(tmp_path, monkeypatch):
    task = one_task(tmp_path)
    order: list = []
    stub(monkeypatch, order=order)
    evaluate(tmp_path / "x", [task], reps=8, seed=7)
    orders = [tuple(a for _, a in order[i:i + 3]) for i in range(0, len(order), 3)]
    again: list = []
    stub(monkeypatch, order=again)
    evaluate(tmp_path / "y", [task], reps=8, seed=7)
    assert order == again and len(set(orders)) > 1  # reproducible for a seed, and not always the same arm first


def test_a_run_that_thought_it_was_done_and_was_wrong_is_a_false_pass(tmp_path, monkeypatch):
    stub(monkeypatch, solved={"single-shot": False, "retry": False, "auto-mate": False}, verified={"auto-mate": True})
    results = {r.arm: r for r in evaluate(tmp_path, [one_task(tmp_path)])}
    assert results["auto-mate"].verified and results["auto-mate"].false_pass  # its own gates said yes
    assert results["single-shot"].verified and results["single-shot"].false_pass  # the visible checks passed, the hidden ones did not
    assert results["retry"].false_pass


def test_a_failure_that_the_run_itself_noticed_is_not_a_false_pass(tmp_path, monkeypatch):
    stub(monkeypatch, solved={"single-shot": False, "auto-mate": False}, verified={"auto-mate": False}, visible=False)
    results = {r.arm: r for r in evaluate(tmp_path, [one_task(tmp_path)], arms=("single-shot", "auto-mate"))}
    assert not results["single-shot"].verified and not results["single-shot"].false_pass  # the visible checks fail too
    assert not results["auto-mate"].verified and not results["auto-mate"].false_pass  # the loop gave up
    assert "not solved" in (results["single-shot"].note or "")


def test_the_working_directory_is_removed_unless_asked_to_keep_it(tmp_path, monkeypatch):
    stub(monkeypatch)
    task = one_task(tmp_path)
    evaluate(tmp_path, [task], arms=("single-shot",), out=tmp_path / "gone")
    assert list((tmp_path / "gone" / "work").iterdir()) == []
    evaluate(tmp_path, [task], arms=("single-shot",), out=tmp_path / "kept", keep=True)
    assert [p.name for p in (tmp_path / "kept" / "work").iterdir()] == ["greet-feature.single-shot.0"]


def test_the_run_cap_cannot_exceed_the_total_cap(tmp_path, monkeypatch):
    stub(monkeypatch)
    with pytest.raises(ConfigError, match="cannot be larger"):
        evaluate(tmp_path, [one_task(tmp_path)], total=1.0, run=2.0)


def test_tokens_and_calls_are_summed_per_run(tmp_path, monkeypatch):
    stub(monkeypatch)
    (single,) = evaluate(tmp_path, [one_task(tmp_path)], arms=("single-shot",))
    assert (single.calls, single.input, single.output, single.cache_read, single.cache_write) == (1, 10, 5, 2, 1)


# ------------------------------------------------------------------ the report


def run_result(arm, task="t", rep=0, **kw) -> RunResult:
    data = dict(task=task, arm=arm, rep=rep, resolved=False, verified=False, false_pass=False)
    return RunResult(**{**data, **kw})


def test_wilson_interval_is_wide_for_few_runs_and_never_leaves_zero_to_one():
    assert wilson(0, 0) == (0.0, 1.0)
    low, high = wilson(3, 3)
    assert low == pytest.approx(0.4385, abs=1e-3) and high == pytest.approx(1.0)
    low, high = wilson(1, 2)
    assert (low, high) == (pytest.approx(0.0945, abs=1e-3), pytest.approx(0.9055, abs=1e-3))
    assert wilson(0, 10)[0] == pytest.approx(0.0, abs=1e-9)


def test_the_report_divides_all_spend_including_failed_runs_by_the_resolved_runs():
    results = [
        run_result("a", task="t", resolved=True, verified=True, cost_usd=0.10, input=100, calls=1, iterations=1),
        run_result("a", task="u", verified=True, false_pass=True, cost_usd=0.30, input=300, calls=2, iterations=3),
        run_result("b", task="t", error="engine broke", cost_usd=0.50),
    ]
    outcomes, spend, per_resolved, matrix, _ = render(results).split("\n\n")

    def row(section: str, first: str) -> list[str]:
        return next(line.split() for line in section.splitlines() if line.split()[0] == first)

    a, b = row(outcomes, "a"), row(outcomes, "b")
    assert a[:3] == ["a", "2", "1/2"] and a[4:] == ["2", "1", "0", "2.0"]  # runs, resolved, then verified, false pass, errors, iterations
    assert b[:3] == ["b", "1", "0/1"] and b[4:] == ["0", "0", "1", "0.0"]
    assert row(spend, "a")[1] == "3" and row(spend, "a")[-2] == "0.400"  # three calls, all spend
    assert row(per_resolved, "a") == ["a", "400", "0", "0", "0", "0.400"]  # the failed run's spend is in the numerator
    assert row(per_resolved, "b") == ["b", "-", "-", "-", "-", "-"]  # nothing resolved: no per-resolved figure
    assert row(matrix, "t") == ["t", "1/1", "0/1"] and row(matrix, "u") == ["u", "0/1", "-"]


def test_the_report_states_its_limits_and_only_mentions_what_applies():
    text = render([run_result("single-shot", resolved=True, unknown_cost_calls=2)])
    assert "anecdotes" in text and "2 call(s) reported no cost" in text and "approves its own plan" not in text
    assert "approves its own plan" in render([run_result("auto-mate")])
    assert render([]) == "No runs recorded."


def test_results_round_trip_and_garbage_is_named_by_its_line(tmp_path):
    path = tmp_path / "results.jsonl"
    path.write_text(run_result("a").model_dump_json() + "\n\nnot json\n")
    with pytest.raises(ConfigError, match=r"line 3"):
        load_results(path)
    path.write_text(run_result("a", cost_usd=0.5).model_dump_json() + "\n")
    assert load_results(tmp_path)[0].cost_usd == 0.5  # a directory works as well as the file
    with pytest.raises(ConfigError, match="no results"):
        load_results(tmp_path / "missing")


# ------------------------------------------------------------------ the command line


def test_validate_command_passes_a_good_corpus_and_fails_a_broken_one(tmp_path):
    corpus = mini_corpus(tmp_path)
    good = runner.invoke(evals_cli.app, ["validate", "--corpus", str(corpus)])
    assert good.exit_code == 0 and "ok    greet-feature" in good.output
    write(corpus / "greet-feature/hidden/tests/test_greet_hidden.py", "def test_hidden():\n    assert True\n")
    bad = runner.invoke(evals_cli.app, ["validate", "--corpus", str(corpus)])
    assert bad.exit_code == 1 and "FAIL  greet-feature" in bad.output and "nothing to solve" in bad.output


def test_run_needs_a_cap(tmp_path):
    out = runner.invoke(evals_cli.app, ["run", "--out", str(tmp_path / "o"), "--corpus", str(mini_corpus(tmp_path))])
    assert out.exit_code == 2 and "max-total-usd" in out.output


def test_run_refuses_to_use_the_real_engine_inside_a_test_run(tmp_path, monkeypatch):
    fake = tmp_path / "bin" / "claude"  # should the guard ever break, the "real" engine on PATH is a harmless fake
    write(fake, FAKE_CLI)
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(fake.parent))
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "invocation.json"))
    out = runner.invoke(evals_cli.app, ["run", "--out", str(tmp_path / "o"), "--max-total-usd", "1", "--corpus", str(mini_corpus(tmp_path)), "--yes"])
    assert out.exit_code == 1 and "refusing to start real model runs" in out.output and not (tmp_path / "o").exists()


@pytest.mark.parametrize("extra, message", [(["--arms", "ultracode"], "--arms must be"), (["--tasks", "nope"], "unknown task id")])
def test_run_rejects_unknown_arms_and_tasks_before_spending(tmp_path, monkeypatch, extra, message):
    monkeypatch.setattr(evals_cli, "make_executor", lambda cfg: FakeExecutor())
    out = runner.invoke(evals_cli.app, ["run", "--out", str(tmp_path / "o"), "--max-total-usd", "1", "--corpus", str(mini_corpus(tmp_path)), "--yes", *extra])
    assert out.exit_code == 1 and message in out.output and not (tmp_path / "o").exists()


def test_run_asks_first_and_starts_nothing_when_declined(tmp_path, monkeypatch):
    executor = FakeExecutor()
    monkeypatch.setattr(evals_cli, "make_executor", lambda cfg: executor)
    out = runner.invoke(evals_cli.app, ["run", "--out", str(tmp_path / "o"), "--max-total-usd", "3", "--corpus", str(mini_corpus(tmp_path))], input="n\n")
    assert out.exit_code == 1 and "3 run(s)" in out.output and "$3.00 in total" in out.output and "Start?" in out.output
    assert not executor.requests and not (tmp_path / "o").exists()


def test_run_executes_the_chosen_arm_prints_the_report_and_report_reads_it_back(tmp_path, monkeypatch):
    executor = FakeExecutor(solve)
    monkeypatch.setattr(evals_cli, "make_executor", lambda cfg: executor)
    out_dir = tmp_path / "o"
    out = runner.invoke(evals_cli.app, ["run", "--out", str(out_dir), "--max-total-usd", "3", "--corpus", str(mini_corpus(tmp_path)), "--arms", "single-shot", "--yes"])
    assert out.exit_code == 0, out.output
    assert "greet-feature / single-shot / rep 0: resolved" in out.output and "Outcomes" in out.output and "1/1" in out.output
    again = runner.invoke(evals_cli.app, ["report", str(out_dir)])
    assert again.exit_code == 0 and "single-shot" in again.output and "Per resolved run" in again.output
