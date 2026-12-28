"""CLI tests: real Typer app + orchestrator + git; only the AI engine is scripted."""

from __future__ import annotations

import re
import stat
from pathlib import Path

import pytest
from typer.testing import CliRunner

from conftest import plain, run_git
from fakes import FAKE_CLI, FakeExecutor, failure, result
from harness import CRITERIA, GOOD, PLAN, TASK, implement, plan_step, review, write_project_config
from loop_engineering import cli
from loop_engineering.errors import FailureClass
from loop_engineering.executors.base import Executor
from loop_engineering.home import Home
from loop_engineering.smoke import EXPECTED

runner = CliRunner()


@pytest.fixture
def env(home: Home, git_repo: Path, monkeypatch):
    write_project_config(home, git_repo)

    class Ctx:
        def __init__(self) -> None:
            self.home, self.repo = home, git_repo
            self.executor: Executor = FakeExecutor()

        def use(self, *steps) -> FakeExecutor:
            self.executor = FakeExecutor(*steps)
            return self.executor

        def invoke(self, *args: str, input: str | None = None):
            return runner.invoke(cli.app, ["--home", str(home.root), *args], input=input)

        def run(self, *extra: str, input: str | None = None):
            return self.invoke("run", "--repo", str(git_repo), "--task", TASK, *[x for c in CRITERIA for x in ("-c", c)], *extra, input=input)

        def task_id(self) -> str:
            return re.search(r"Task (\d{8}-\d{6}-[0-9a-f]{4})", self.last).group(1)

    ctx = Ctx()
    monkeypatch.setattr(cli, "make_executor", lambda cfg: ctx.executor)
    return ctx


def ok(result_, code: int = 0):
    assert result_.exit_code == code, result_.output
    return result_.output


# ------------------------------------------------------------ init / doctor


def test_init_creates_home_and_default_config_and_is_idempotent(tmp_path):
    home = tmp_path / "h"
    first = runner.invoke(cli.app, ["--home", str(home), "init"])
    assert "Created" in ok(first) and (home / "config.yaml").exists() and (home / "projects").is_dir()
    assert "Already initialised" in ok(runner.invoke(cli.app, ["--home", str(home), "init"]))


def test_help_lists_every_command_with_a_description():
    out = plain(ok(runner.invoke(cli.app, ["--help"])))
    for cmd in ("init", "doctor", "run", "history", "report", "approve", "reject", "cancel", "resume", "clean", "smoke-test", "task", "project"):
        assert cmd in out
    assert "Pin a model alias" in plain(ok(runner.invoke(cli.app, ["run", "--help"])))


def test_doctor_reports_ok_warn_and_never_prints_account_identifiers(tmp_path, git_repo, monkeypatch):
    fake = tmp_path / "claude"
    fake.write_text(FAKE_CLI)
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    home = Home(tmp_path / "h")
    home.init()
    home.config_path.write_text(f"claude: {{executable: {fake}}}\n")
    write_project_config(home, git_repo)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-abcdefghijklmnop")
    out = ok(runner.invoke(cli.app, ["--home", str(home.root), "doctor", "--repo", str(git_repo)]))
    assert "[ok  ] python" in out and "[ok  ] git" in out and "[ok  ] claude code cli: 9.9.9" in out
    assert "logged in via claude.ai, plan team" in out and "secret@example.com" not in out
    assert "[warn] api key env" in out and "stripped from agent runs" in out
    assert "[ok  ] verification config: tests(test)" in out and "[ok  ] working tree: clean" in out
    assert "abcdefghijklmnop" not in out


def test_doctor_fails_with_actionable_messages(tmp_path, git_repo):
    uninit = runner.invoke(cli.app, ["--home", str(tmp_path / "nope"), "doctor"])
    assert uninit.exit_code == 1 and "loop-engineering init" in uninit.output
    home = Home(tmp_path / "h")
    home.init()
    home.config_path.write_text("claude: {executable: definitely-not-installed}\n")
    out = runner.invoke(cli.app, ["--home", str(home.root), "doctor", "--repo", str(git_repo)]).output
    assert "[FAIL] claude code cli" in out and "not found on PATH" in out
    assert "[FAIL] verification config" in out and "no required 'test' check" in out


# -------------------------------------------------------------- run + review


def test_run_to_approval_then_inspect_and_approve_without_commit(env, git_repo):
    env.use(plan_step(), implement(), review())
    out = ok(env.run())
    env.last = out
    tid = env.task_id()
    assert "Registered project" not in out  # registered by write_project_config's ensure()
    assert "waiting for your approval" in out and "nothing committed, merged or pushed" in out
    assert f"loop-engineering approve {tid}" in out and "final-report.md" in out

    hist = ok(env.invoke("history", "--repo", str(git_repo)))
    assert tid in hist and "AWAITING_APPROVAL" in hist and "Add a greet" in hist
    show = ok(env.invoke("task", "show", tid, "--repo", str(git_repo)))
    for needle in ("AWAITING_APPROVAL", "Timeline:", "PLANNING", "Iterations:", "Agent invocations:", "planner", "implementer", "verifier", "standard"):
        assert needle in show
    it = ok(env.invoke("task", "iteration", tid, "1", "--repo", str(git_repo)))
    assert "Checks:" in it and "Gates:" in it and "all_required_checks_pass" in it and "PASS" in it and "unverified" in it
    assert "Original requirement" in ok(env.invoke("report", tid, "--repo", str(git_repo)))

    approved = ok(env.invoke("approve", tid, "--repo", str(git_repo), "--yes"))
    assert "Approved" in approved and "uncommitted in" in approved
    assert run_git(git_repo, "status", "--porcelain") == "" and run_git(git_repo, "branch", "--show-current") == "main"


def test_approve_asks_twice_commit_defaults_to_no_and_commit_is_branch_local(env, git_repo):
    env.use(plan_step(), implement(), review())
    env.last = ok(env.run())
    tid, head = env.task_id(), run_git(git_repo, "rev-parse", "HEAD")

    declined = env.invoke("approve", tid, "--repo", str(git_repo), input="n\n")
    assert declined.exit_code == 1 and "Not approved" in declined.output
    assert "AWAITING_APPROVAL" in ok(env.invoke("history", "--repo", str(git_repo)))

    out = ok(env.invoke("approve", tid, "--repo", str(git_repo), input="y\ny\nAdd greet\n"))  # approve, commit, message
    assert "Committed" in out and "Merging is up to you" in out
    branch = f"loop/{tid}"
    assert run_git(git_repo, "log", "-1", "--format=%s", branch) == "Add greet"
    assert run_git(git_repo, "rev-parse", "HEAD") == head and run_git(git_repo, "branch", "--show-current") == "main"


def test_approve_yes_alone_never_commits_but_commit_flag_does(env, git_repo):
    env.use(plan_step(), implement(), review())
    env.last = ok(env.run())
    tid = env.task_id()
    out = ok(env.invoke("approve", tid, "--repo", str(git_repo), "--yes", "--commit", "-m", "scripted commit"))
    assert "Committed" in out and run_git(git_repo, "log", "-1", "--format=%s", f"loop/{tid}") == "scripted commit"


def test_reject_and_clean_and_commands_work_from_outside_the_repository(env, git_repo, tmp_path, monkeypatch):
    env.use(plan_step(), implement(), review())
    env.last = ok(env.run())
    tid = env.task_id()
    elsewhere = tmp_path / "somewhere-else"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)  # no --repo and not in a git repository: the owning project is found by task id
    assert "rejected" in ok(env.invoke("reject", tid, "--reason", "wrong approach"))
    refused = env.invoke("clean", tid)
    assert refused.exit_code == 1 and "uncommitted changes" in refused.output
    assert "Worktree removed" in ok(env.invoke("clean", tid, "--force"))


def test_planner_proposed_criteria_are_confirmed_interactively(env, git_repo):
    env.use(plan_step(), implement(), review())
    out = ok(env.invoke("run", "--repo", str(git_repo), "--task", TASK, input="y\n"))
    assert "planner proposes these acceptance criteria" in out and "waiting for your approval" in out
    env.use(plan_step())
    declined = env.invoke("run", "--repo", str(git_repo), "--task", TASK, input="n\n\n")
    assert declined.exit_code == 3 and "not confirmed" in declined.output  # cancelled, exit code 3


# ------------------------------------------------------------------ failures


def test_agent_failure_exits_1_with_the_reason_and_a_resume_hint(env, git_repo):
    env.use(plan_step(), failure(FailureClass.AGENT_EXECUTION, "claude exited 1"))
    r = env.run()
    assert r.exit_code == 1 and "FAILED: claude exited 1" in r.output and "loop-engineering resume" in r.output


def test_max_iterations_failure_is_not_offered_for_resume(env, git_repo):
    env.use(plan_step(), implement("def greet(n):\n    return 'x'\n"), review(met=False))
    r = env.run("--max-iterations", "1")
    assert r.exit_code == 1 and "maximum iterations (1)" in r.output and "resume" not in r.output


def test_resume_shows_findings_asks_first_and_then_continues(env, git_repo):
    env.use(plan_step(), failure(FailureClass.USAGE_LIMIT, "resets at 5pm"))
    env.last = env.run().output
    tid = env.task_id()
    env.use(implement(), review())
    declined = env.invoke("resume", tid, "--repo", str(git_repo), input="n\n")
    assert declined.exit_code == 1 and "stopped in IMPLEMENTING" in declined.output and "usage_limit" in declined.output
    assert env.executor.requests == []  # nothing restarted without agreement
    out = ok(env.invoke("resume", tid, "--repo", str(git_repo), input="y\n"))
    assert "waiting for your approval" in out


def test_dirty_checkout_invalid_repo_and_bad_inputs_are_one_line_errors(env, git_repo, tmp_path):
    (git_repo / "wip.txt").write_text("x")
    dirty = env.run()
    assert dirty.exit_code == 1 and "error: " in dirty.output and "uncommitted changes" in dirty.output and "Traceback" not in dirty.output
    (git_repo / "wip.txt").unlink()
    missing = env.invoke("run", "--repo", str(tmp_path / "missing"), "--task", TASK)
    assert missing.exit_code == 1 and "does not exist" in missing.output
    assert "at least 10 characters" in env.invoke("run", "--repo", str(git_repo), "--task", "fix").output
    assert env.invoke("task", "show", "nope").exit_code == 1


def test_ctrl_c_exits_130_and_tells_the_user_how_to_continue(env, git_repo):
    env.use(plan_step(), KeyboardInterrupt())
    r = env.run()
    assert r.exit_code == 130 and "Interrupted" in r.output and "loop-engineering resume" in r.output
    assert "FAILED" in ok(env.invoke("history", "--repo", str(git_repo)))


def test_cancel_an_idle_task(env, git_repo):
    from loop_engineering.session import open_session
    from loop_engineering.orchestrator import Orchestrator
    orch = Orchestrator(open_session(env.home, git_repo), FakeExecutor())
    t = orch.create_task(TASK, CRITERIA)
    assert "CANCELLED" in ok(env.invoke("cancel", t.task_id, "--repo", str(git_repo)))


# ----------------------------------------------------- projects + smoke test


def test_history_is_per_project_and_all_projects_is_opt_in(env, git_repo, tmp_path):
    env.use(plan_step(), implement(), review())
    env.last = ok(env.run())
    tid = env.task_id()
    other = tmp_path / "other"
    other.mkdir()
    run_git(tmp_path, "init", "-q", "-b", "main", str(other))
    run_git(other, "config", "user.email", "t@e.com")
    run_git(other, "config", "user.name", "T")
    (other / "a.txt").write_text("a")
    run_git(other, "add", "-A")
    run_git(other, "commit", "-q", "-m", "i")
    write_project_config(env.home, other)
    assert "No tasks yet" in ok(env.invoke("history", "--repo", str(other)))
    assert tid in ok(env.invoke("history", "--repo", str(git_repo)))
    assert tid in ok(env.invoke("history", "--all-projects"))
    unregistered = tmp_path / "unregistered"
    unregistered.mkdir()
    run_git(tmp_path, "init", "-q", "-b", "main", str(unregistered))
    run_git(unregistered, "-c", "user.email=t@e.com", "-c", "user.name=T", "commit", "-q", "--allow-empty", "-m", "i")
    r = env.invoke("history", "--repo", str(unregistered))
    assert r.exit_code == 1 and "no tasks have been run" in r.output
    assert len(env.home.projects()) == 2  # looking at a repo registers nothing


def test_project_list_show_and_remove_never_delete_data_without_purge(env, git_repo):
    env.use(plan_step(), implement(), review())
    env.last = ok(env.run())
    slug = env.home.project(git_repo).slug
    assert slug in ok(env.invoke("project", "list")) and str(git_repo.resolve()) in ok(env.invoke("project", "show", slug))
    assert "Deregistered" in ok(env.invoke("project", "remove", slug))
    assert env.home.project(git_repo).db_path.exists() and env.home.projects() == []

    write_project_config(env.home, git_repo)  # registers again and finds the old data
    assert "No projects" not in ok(env.invoke("project", "list"))
    assert env.invoke("project", "remove", slug, "--purge", input="n\n").exit_code == 1
    assert env.home.project(git_repo).db_path.exists()
    assert "Purged" in ok(env.invoke("project", "remove", slug, "--purge", "--yes"))
    assert not env.home.project(git_repo).dir.exists() and run_git(git_repo, "branch", "--list", "loop/*") != ""


def test_smoke_test_command_reports_success_and_failure(env):
    env.use(result(EXPECTED, cost=0.01))
    assert "integration works" in ok(env.invoke("smoke-test"))
    env.use(failure(FailureClass.AGENT_EXECUTION, "no network"))
    bad = env.invoke("smoke-test")
    assert bad.exit_code == 1 and "no network" in bad.output
