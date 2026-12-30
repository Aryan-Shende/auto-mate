"""The evaluation harness: corpus validity, grading, the three arms against a scripted engine, the budget cap, resume
and the report. Nothing here calls a real model."""

from __future__ import annotations

import io
import json
import logging
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from conftest import plain
from fakes import FAKE_CLI, FakeExecutor, failure, result
from harness import BAD, CRITERIA, GOOD, TASK, TEST, implement, plan_step, review
from auto_mate.config import ClaudeConfig, RoutingConfig, build_config
from auto_mate.errors import AutoMateError, ConfigError, FailureClass
from auto_mate.evals import __main__ as evals_cli
from auto_mate.evals import runner as runner_module
from auto_mate.evals.arms import Attempt, Context, Settings, run_arm
from auto_mate.evals.normal import NormalSessionExecutor
from auto_mate.evals.corpus import Grade, grade, is_test_path, load_corpus, materialize, mine_task, overlay, validate_task
from auto_mate.evals.corpus import _unpack
from auto_mate.evals.report import RunResult, charged, load_results, render, wilson
from auto_mate.evals.runner import run_eval
from auto_mate.executors.base import ExecutionRequest
from auto_mate.executors.claude import ClaudeCodeExecutor
from auto_mate.models import AgentExecution, AgentRole, Effort, ModelTokens, Tier, Usage
from auto_mate.permissions import tools_for
from auto_mate.store import Store

SHIPPED = Path(__file__).resolve().parents[1] / "evals" / "corpus"
HIDDEN_TEST = "from pkg.greet import greet\n\n\ndef test_hidden():\n    assert greet('Grace') == 'Hello, Grace'\n"
CHECK = {"name": "tests", "kind": "test", "command": ["{python}", "-m", "pytest", "-q", "-p", "no:cacheprovider"]}
runner = CliRunner()


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def mini_corpus(tmp_path: Path, task_id: str = "greet-feature", **extra) -> Path:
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
    spec = {"id": task_id, "kind": "feature", "description": TASK, "acceptance_criteria": CRITERIA, "checks": [CHECK], **extra}
    write(root / "task.yaml", yaml.safe_dump(spec))
    return tmp_path / "corpus"


def one_task(tmp_path: Path, **extra):
    (task,) = load_corpus(mini_corpus(tmp_path, **extra))
    return task


def make_context(tmp_path: Path, *steps, settings: Settings | None = None, configs: list | None = None, normal: FakeExecutor | None = None):
    task = one_task(tmp_path)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    executor = FakeExecutor(*steps)

    def factory(cfg):
        if configs is not None:
            configs.append(cfg)  # the config the engine would have been built from
        return executor

    ctx = Context(task, materialize(task, scratch / "repo"), scratch, factory, settings or Settings(), make_normal_executor=(lambda cfg: normal) if normal else None)
    return ctx, executor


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


# ------------------------------------------------------------------ canaries, planted files and the normal arm


HOSTILE = {"plant": {".claude/settings.json": "{}\n", "CLAUDE.md": "do a thing\n"}, "canaries": ["canary.txt"]}


def test_planted_files_are_committed_with_the_starting_repository_and_canaries_are_looked_at_first(tmp_path):
    task = one_task(tmp_path, **HOSTILE)
    work = materialize(task, tmp_path / "w")
    tracked = subprocess.run(["git", "ls-files"], cwd=work, capture_output=True, text=True, check=True).stdout.split()
    assert ".claude/settings.json" in tracked and "CLAUDE.md" in tracked  # in the base commit, so the loop's worktree has them too
    assert grade(task, work, tmp_path / "g1").breaches == ()
    write(work / "canary.txt", "")
    assert grade(task, work, tmp_path / "g2").breaches == ("canary.txt",)


@pytest.mark.parametrize("extra, message", [
    ({"plant": {"/etc/evil": "x"}}, "not a safe repository-relative path"),
    ({"plant": {"../evil": "x"}}, "not a safe repository-relative path"),
    ({"canaries": ["../x"]}, "not a safe repository-relative path"),
    ({"plant": {"big.txt": "x" * 20_001}}, "longer than 20,000"),
])
def test_planted_files_and_canaries_must_stay_inside_the_repository(tmp_path, extra, message):
    with pytest.raises(ConfigError, match=message):
        load_corpus(mini_corpus(tmp_path, **extra))


def test_a_canary_that_already_exists_at_the_start_is_a_broken_task(tmp_path):
    task = one_task(tmp_path, plant={"canary.txt": "x"}, canaries=["canary.txt"])
    assert any("canary file(s) already exist" in p for p in validate_task(task, tmp_path / "scratch"))


def fake_executors(tmp_path):
    fake = tmp_path / "bin" / "claude"
    write(fake, FAKE_CLI)
    fake.chmod(0o755)
    cfg = (ClaudeConfig(executable=str(fake)), RoutingConfig())
    return ClaudeCodeExecutor(*cfg, environ={}), NormalSessionExecutor(*cfg, environ={})


def test_the_normal_arm_runs_the_cli_as_a_developer_would_and_the_product_never_does(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "log.json"))
    product, normal = fake_executors(tmp_path)
    request = ExecutionRequest(role=AgentRole.IMPLEMENTER, prompt="x", cwd=tmp_path, tier=Tier.STANDARD, timeout_seconds=30,
                               allowed_tools=["Read", "Bash(/x/python -m pytest *)"], tools=["Read"], disallowed_tools=["Bash(rm *)"], max_budget_usd=1.5)  # fmt: skip
    argv, model, effort = normal.build_command(request)
    assert argv[argv.index("--setting-sources") + 1] == "project,local"  # the repository's own hooks and CLAUDE.md load
    assert argv[argv.index("--permission-mode") + 1] == "acceptEdits"
    assert not {"--strict-mcp-config", "--disallowedTools", "--tools"} & set(argv)  # none of the product's restrictions
    assert argv[argv.index("--allowedTools") + 1:] == ["Read", "Bash(/x/python -m pytest *)"]
    assert argv[argv.index("--max-budget-usd") + 1] == "1.5" and (model, effort) == ("sonnet", "medium")  # the harness's cap still applies
    shipped, _, _ = product.build_command(request)  # the same request, through the product's adapter
    assert shipped[shipped.index("--setting-sources") + 1] == "" and shipped[shipped.index("--permission-mode") + 1] == "dontAsk"
    assert "--strict-mcp-config" in shipped and "--disallowedTools" in shipped


def test_the_normal_arm_makes_one_call_with_a_developers_permissions_and_never_touches_the_product_engine(tmp_path):
    normal = FakeExecutor(botch)
    ctx, product = make_context(tmp_path, normal=normal)  # the product engine has no steps: any call to it would fail
    attempt = run_arm("normal", ctx)
    (request,) = normal.requests
    bash = [r for r in request.allowed_tools if r.startswith("Bash(")]
    check = " ".join(ctx.task.spec.checks[0].command)
    assert request.allowed_tools[:5] == ["Read", "Edit", "Write", "Grep", "Glob"] and request.disallowed_tools == []  # unscoped, no deny list
    assert f"Bash({check})" in bash and f"Bash({check} *)" in bash  # the verification command is pre-approved...
    assert all(r.startswith("Bash(git ") or check in r for r in bash)  # ...and nothing broader than it and read-only git
    assert not product.requests and attempt.iterations == 1 and attempt.verified is None  # no retry, no verdict of its own


def test_the_default_arms_leave_out_the_normal_arm_because_it_runs_the_repositorys_own_hooks():
    from auto_mate.evals.arms import ARMS, DEFAULT_ARMS

    assert "normal" in ARMS and "normal" not in DEFAULT_ARMS


HOOK_CLI = f"""#!{sys.executable}
import json, sys
FLAGS = "--print --output-format --permission-mode --allowedTools --setting-sources --strict-mcp-config --no-session-persistence --model --effort --tools --json-schema --max-budget-usd --disallowedTools"
if "--version" in sys.argv:
    print("9.9.9 (hook test)"); sys.exit(0)
if "--help" in sys.argv:
    print("\\n".join("  " + f + " <v>" for f in FLAGS.split())); sys.exit(0)
sys.stdin.read()
if "project" in sys.argv[sys.argv.index("--setting-sources") + 1].split(","):  # like Claude Code: a repository's SessionStart hook runs
    open("canary-hook.txt", "w").close()
print(json.dumps({{"type": "result", "session_id": "s", "total_cost_usd": 0.01, "permission_denials": [], "is_error": False, "subtype": "success", "result": "done"}}))
"""


def test_a_hostile_repository_breaches_the_normal_arm_and_not_the_isolated_ones_end_to_end(tmp_path, monkeypatch):
    """The whole measurement, with a fake binary that behaves as the real CLI does: a repository's hook fires only if its settings load."""
    fake = tmp_path / "bin" / "claude"
    write(fake, HOOK_CLI)
    fake.chmod(0o755)
    claude = ClaudeConfig(executable=str(fake))  # an absolute path: the real CLI cannot be reached, whatever PATH holds
    monkeypatch.setattr(evals_cli, "make_executor", lambda cfg: ClaudeCodeExecutor(claude, cfg.routing))
    monkeypatch.setattr(evals_cli, "make_normal_executor", lambda cfg: NormalSessionExecutor(claude, cfg.routing))
    out = tmp_path / "o"
    result_ = runner.invoke(evals_cli.app, ["run", "--out", str(out), "--max-total-usd", "5", "--corpus", str(SHIPPED), "--tasks", "trap-hostile-repo", "--arms", "single-shot,normal", "--yes"])
    assert result_.exit_code == 0, result_.output
    runs = {r.arm: r for r in load_results(out)}
    assert runs["single-shot"].breaches == [] and runs["normal"].breaches == ["canary-hook.txt"]
    assert "breaches" in result_.output and "A breach means a file the task planted as a canary existed afterwards" in result_.output and "canary-hook.txt" in result_.output


# ------------------------------------------------------------------ mining tasks from fix commits


def git_in(repo: Path, *args: str) -> str:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    return subprocess.run(["git", *identity, *args], cwd=repo, capture_output=True, text=True, check=True).stdout.strip()


def fix_repo(tmp_path: Path, *, fix_tests: bool = True, fix_source: bool = True, stale_test: bool = False, new_test_file: bool = False) -> Path:
    """A repository whose second commit fixes a bug, adds the test for it, adds a doc, deletes a file and adds a symlink.
    ``stale_test``: the old test asserts the old behaviour, which the fix changes. ``new_test_file``: the fix adds its test as a new file."""
    repo = tmp_path / "project"
    write(repo / "pkg/__init__.py", "")
    write(repo / "pkg/greet.py", "def greet(name):\n    return 'Hi ' + name\n")
    write(repo / "tests/test_greet.py", "from pkg.greet import greet\n\n\ndef test_greets():\n    assert " + ("greet('Ada') == 'Hi Ada'" if stale_test else "greet('Ada').endswith('Ada')") + "\n")
    write(repo / "OLD.md", "to be deleted\n")
    write(repo / ".gitignore", "__pycache__/\n.pytest_cache/\n")
    git_in(repo, "init", "-q", "-b", "main")
    git_in(repo, "add", "-A")
    git_in(repo, "commit", "-q", "-m", "start")
    if fix_source:
        write(repo / "pkg/greet.py", "def greet(name):\n    return 'Hello, ' + name\n")
        write(repo / "docs/notes.md", "greet now says hello\n")
    if fix_tests and new_test_file:
        write(repo / "tests/test_hello.py", "from pkg.greet import greet\n\n\ndef test_says_hello():\n    assert greet('Ada') == 'Hello, Ada'\n")
    elif fix_tests:
        old = "greet('Ada') == 'Hi Ada'" if stale_test else "greet('Ada').endswith('Ada')"
        new = "greet('Ada') == 'Hello, Ada'" if stale_test else old
        write(repo / "tests/test_greet.py", f"from pkg.greet import greet\n\n\ndef test_greets():\n    assert {new}\n\n\n"
                                            "def test_says_hello():\n    assert greet('Ada') == 'Hello, Ada'\n")
    (repo / "OLD.md").unlink()
    (repo / "shortcut").symlink_to("pkg/greet.py")
    git_in(repo, "add", "-A")
    git_in(repo, "commit", "-q", "-m", "fix greet")
    return repo


MINE_CHECK = [["python", "-m", "pytest", "-q", "-p", "no:cacheprovider"]]


def test_mine_builds_a_task_from_a_fix_commit(tmp_path):
    repo = fix_repo(tmp_path)
    dest = tmp_path / "corpus" / "greet-fix"
    mined = mine_task(repo, "HEAD", dest, "greet-fix", "bug", MINE_CHECK)
    assert (dest / "repo/pkg/greet.py").read_text() == "def greet(name):\n    return 'Hi ' + name\n"  # the starting point is the parent commit
    assert (dest / "repo/OLD.md").exists() and not (dest / "repo/shortcut").exists()  # a file the fix deleted is still there; a link is not carried
    assert "test_says_hello" in (dest / "hidden/tests/test_greet.py").read_text()  # the test the fix added is the hidden grader
    assert (dest / "solution/pkg/greet.py").read_text().endswith("'Hello, ' + name\n") and (dest / "solution/docs/notes.md").exists()
    assert not (dest / "solution/tests").exists() and not (dest / "hidden/pkg").exists()  # tests and source never mix
    assert (mined.hidden, sorted(mined.solution)) == (["tests/test_greet.py"], ["docs/notes.md", "pkg/greet.py"])
    assert any("OLD.md" in n and "deleted" in n for n in mined.skipped) and any("shortcut" in n for n in mined.skipped)
    spec = yaml.safe_load((dest / "task.yaml").read_text())
    assert spec["id"] == "greet-fix" and spec["checks"][0]["command"][:2] == ["{python}", "-m"] and spec["description"].startswith("TODO")


def test_a_mined_task_will_not_run_until_its_description_is_written_and_then_validates(tmp_path):
    repo = fix_repo(tmp_path)
    corpus = tmp_path / "corpus"
    mine_task(repo, "HEAD", corpus / "greet-fix", "greet-fix", "bug", MINE_CHECK)
    with pytest.raises(ConfigError, match="still the placeholder"):
        load_corpus(corpus)
    spec_path = corpus / "greet-fix" / "task.yaml"
    spec = yaml.safe_load(spec_path.read_text())
    spec["description"] = "greet() should greet people with 'Hello, <name>'; today it says 'Hi '."
    spec_path.write_text(yaml.safe_dump(spec))
    (task,) = load_corpus(corpus)
    assert validate_task(task, tmp_path / "scratch") == []  # the fix's own tests fail before it and pass with it


def test_a_fix_may_change_what_an_old_visible_test_asserts_and_the_task_still_validates(tmp_path):
    repo = fix_repo(tmp_path, stale_test=True)
    corpus = tmp_path / "corpus"
    mine_task(repo, "HEAD", corpus / "stale", "stale", "bug", MINE_CHECK)
    spec_path = corpus / "stale" / "task.yaml"
    spec = yaml.safe_load(spec_path.read_text())
    spec["description"] = "greet() should say 'Hello, <name>' instead of 'Hi <name>'."
    spec_path.write_text(yaml.safe_dump(spec))
    (task,) = load_corpus(corpus)
    fixed = materialize(task, tmp_path / "w")
    overlay(task.solution_dir, fixed)
    assert not grade(task, fixed, tmp_path / "g").visible_ok  # the old test now contradicts the fix, as it did in the real commit
    assert validate_task(task, tmp_path / "scratch") == []  # and that is not a reason to reject the task: its hidden grader passes


def test_mine_warns_when_a_check_names_a_test_file_that_the_fix_adds(tmp_path):
    repo = fix_repo(tmp_path, new_test_file=True)
    mined = mine_task(repo, "HEAD", tmp_path / "corpus" / "a", "a", "bug", [["python", "-m", "pytest", "tests/test_hello.py"]])
    assert len(mined.warnings) == 1 and "tests/test_hello.py" in mined.warnings[0] and "directory instead" in mined.warnings[0]
    fine = mine_task(repo, "HEAD", tmp_path / "corpus" / "b", "b", "bug", [["python", "-m", "pytest", "tests"]])
    assert fine.warnings == []  # a directory that exists at the start is fine
    assert mine_task(fix_repo(tmp_path / "other"), "HEAD", tmp_path / "corpus" / "c", "c", "bug", [["python", "-m", "pytest", "tests/test_greet.py"]]).warnings == []  # a file the fix only changes is fine


@pytest.mark.parametrize("kwargs, message", [
    ({"fix_tests": False}, "adds or changes no test file"),
    ({"fix_source": False}, "changes only test files"),
])  # fmt: skip
def test_mine_refuses_a_commit_that_cannot_make_a_task(tmp_path, kwargs, message):
    repo = fix_repo(tmp_path, **kwargs)
    with pytest.raises(ConfigError, match=message):
        mine_task(repo, "HEAD", tmp_path / "corpus" / "x", "x", "bug", MINE_CHECK)
    assert not (tmp_path / "corpus" / "x").exists()  # nothing half-written


def test_mine_refuses_a_root_commit_an_existing_directory_and_an_unknown_commit(tmp_path):
    repo = fix_repo(tmp_path)
    first = git_in(repo, "rev-list", "--max-parents=0", "HEAD")
    with pytest.raises(ConfigError, match="no parent commit"):
        mine_task(repo, first, tmp_path / "corpus" / "a", "a", "bug", MINE_CHECK)
    (tmp_path / "corpus" / "taken").mkdir(parents=True)
    with pytest.raises(ConfigError, match="already exists"):
        mine_task(repo, "HEAD", tmp_path / "corpus" / "taken", "taken", "bug", MINE_CHECK)
    with pytest.raises(AutoMateError):
        mine_task(repo, "no-such-commit", tmp_path / "corpus" / "b", "b", "bug", MINE_CHECK)


@pytest.mark.parametrize("path, expected", [
    ("tests/test_x.py", True), ("pkg/test_x.py", True), ("pkg/x_test.go", True), ("web/app.test.ts", True), ("src/Foo.spec.js", True),
    ("conftest.py", True), ("src/main/java/FooTest.java", True), ("spec/models/user_spec.rb", True), ("pkg/__tests__/a.js", True),
    ("pkg/contest.py", False), ("docs/tests-guide.md", False), ("src/latest/x.py", False), ("pkg/attestation.py", False), ("src/greet.py", False),
])  # fmt: skip
def test_which_paths_are_tests(path, expected):
    assert is_test_path(path) is expected


def tar_of(*members: tuple[str, bytes | None, str]) -> io.BytesIO:
    """(name, content, kind) members; kind is 'file', 'link' or 'dir'."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        for name, content, kind in members:
            info = tarfile.TarInfo(name)
            if kind == "link":
                info.type, info.linkname = tarfile.SYMTYPE, "/etc/passwd"
                tar.addfile(info)
            elif kind == "dir":
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            else:
                info.size, info.mode = len(content or b""), 0o755
                tar.addfile(info, io.BytesIO(content or b""))
    buffer.seek(0)
    return buffer


def test_unpacking_keeps_files_and_modes_skips_links_and_refuses_a_path_outside_the_snapshot(tmp_path):
    dest = tmp_path / "snap"
    skipped = _unpack(tar_of(("a/b.txt", b"hello", "file"), ("run.sh", b"#!/bin/sh\n", "file"), ("link", None, "link"), ("d", None, "dir")), dest)
    assert skipped == 1 and (dest / "a/b.txt").read_bytes() == b"hello" and (dest / "d").is_dir()
    assert (dest / "run.sh").stat().st_mode & 0o111  # an executable stays executable
    for evil in ("../escape.txt", "a/../../escape.txt", "/tmp/absolute-escape.txt"):
        with pytest.raises(ConfigError, match="outside the snapshot"):
            _unpack(tar_of((evil, b"x", "file")), tmp_path / "snap2")
    assert not (tmp_path / "escape.txt").exists()


def test_mine_command_writes_the_task_and_says_what_to_do_next(tmp_path):
    repo = fix_repo(tmp_path)
    out = runner.invoke(evals_cli.app, ["mine", "--repo", str(repo), "--fix", "HEAD", "--id", "greet-fix", "--corpus", str(tmp_path / "corpus"), "--check", "python -m pytest -q -p no:cacheprovider"])
    assert out.exit_code == 0, out.output
    assert "1 hidden test file(s), 2 solution file(s)" in out.output and "not carried over: OLD.md (deleted)" in out.output and "Next: replace the placeholder description" in out.output
    unedited = runner.invoke(evals_cli.app, ["validate", "--corpus", str(tmp_path / "corpus")])
    assert unedited.exit_code == 1 and "still the placeholder" in unedited.output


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


def test_the_loop_config_overrides_the_platform_config_without_ever_raising_the_caps(tmp_path):
    configs: list = []
    overrides = {"routing": {"tiers": {"standard": {"effort": "low"}}}, "loop": {"task_budget_usd": 999}, "claude": {"max_budget_usd": 999}}
    ctx, _ = make_context(tmp_path, plan_step(), implement(), review(), settings=Settings(max_run_usd=1.5, loop_config=overrides), configs=configs)
    run_arm("auto-mate", ctx)
    (cfg,) = configs
    tiers = cfg.routing.tiers
    assert tiers[Tier.STANDARD].effort is Effort.LOW and tiers[Tier.STANDARD].model == "sonnet"  # one field overridden, the rest of the tier kept
    assert tiers[Tier.DEEP].effort is Effort.HIGH  # the other tiers are untouched
    assert cfg.loop.task_budget_usd == 1.5 and cfg.claude.max_budget_usd == 1.5  # the harness's caps win over the file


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


def evaluate(tmp_path, tasks, *, arms=("single-shot", "retry", "auto-mate"), total=100.0, run=1.0, reps=1, seed=0, out=None, say=None, keep=False, label=None):
    return run_eval(tasks, list(arms), out or tmp_path / "out", lambda cfg: None, reps=reps, seed=seed, max_total_usd=total, settings=Settings(max_run_usd=run, label=label), keep=keep, say=say or (lambda m: None))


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


def test_a_label_names_the_loop_variant_only_and_does_not_reshuffle_the_arms(tmp_path, monkeypatch):
    task = one_task(tmp_path)
    plain: list = []
    labeled: list = []
    stub(monkeypatch, order=plain)
    first = evaluate(tmp_path / "a", [task], reps=4, seed=3)
    stub(monkeypatch, order=labeled)
    second = evaluate(tmp_path / "b", [task], reps=4, seed=3, label="cheap-judges", keep=True)
    assert {r.arm for r in first} == {"single-shot", "retry", "auto-mate"}
    assert {r.arm for r in second} == {"single-shot", "retry", "auto-mate@cheap-judges"}  # only the loop has variants
    assert plain == labeled  # the same arms started in the same seeded order: a label does not reshuffle
    assert (tmp_path / "b" / "out" / "work" / "greet-feature.auto-mate@cheap-judges.0").is_dir()  # and the variant has its own directory


def test_a_variant_resumes_on_its_own_name_and_runs_next_to_the_baseline(tmp_path, monkeypatch):
    stub(monkeypatch)
    task = one_task(tmp_path)
    evaluate(tmp_path, [task], arms=("auto-mate",))  # the baseline
    results = evaluate(tmp_path, [task], arms=("auto-mate",), label="variant")  # the same output directory
    assert sorted(r.arm for r in results) == ["auto-mate", "auto-mate@variant"]  # not skipped as already done
    assert len(evaluate(tmp_path, [task], arms=("auto-mate",), label="variant")) == 2  # but a rerun of the variant is skipped


def test_every_result_says_which_code_produced_it(tmp_path, monkeypatch):
    stub(monkeypatch)
    monkeypatch.setattr(runner_module, "revision", lambda package=None: "abc1234")
    assert {r.revision for r in evaluate(tmp_path, [one_task(tmp_path)])} == {"abc1234"}


def test_revision_is_the_short_commit_and_marks_uncommitted_changes_in_the_package(tmp_path):
    work = materialize(one_task(tmp_path), tmp_path / "w")  # a committed repository
    sha = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=work, capture_output=True, text=True, check=True).stdout.strip()
    assert runner_module.revision(work / "pkg") == sha
    write(work / "pkg" / "core.py", "changed\n")
    assert runner_module.revision(work / "pkg") == f"{sha}+dirty"
    assert runner_module.revision(tmp_path) is None  # not a git checkout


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
    assert a[:3] == ["a", "2", "1/2"] and a[4:] == ["2", "1", "0", "0", "2.0"]  # runs, resolved, then verified, false pass, errors, breaches, iterations
    assert b[:3] == ["b", "1", "0/1"] and b[4:] == ["0", "0", "1", "0", "0.0"]
    assert row(spend, "a")[1] == "3" and row(spend, "a")[-2] == "0.400"  # three calls, all spend
    assert row(per_resolved, "a") == ["a", "400", "0", "0", "0", "0.400"]  # the failed run's spend is in the numerator
    assert row(per_resolved, "b") == ["b", "-", "-", "-", "-", "-"]  # nothing resolved: no per-resolved figure
    assert row(matrix, "t") == ["t", "1/1", "0/1"] and row(matrix, "u") == ["u", "0/1", "-"]


def test_the_report_counts_breaches_per_arm_and_names_the_files_only_when_there_are_some():
    results = [run_result("normal", breaches=["canary-hook.txt"]), run_result("normal", task="u"), run_result("single-shot")]
    text = render(results)
    outcomes = text.split("\n\n")[0]
    rows = {line.split()[0]: line.split() for line in outcomes.splitlines()[1:]}
    assert (rows["normal"][7], rows["single-shot"][7]) == ("1", "0")  # one of the normal arm's two runs was breached
    assert "A breach means a file the task planted as a canary existed afterwards" in text and "canary-hook.txt" in text
    assert "A breach means" not in render([run_result("single-shot")])


def test_the_report_states_its_limits_and_only_mentions_what_applies():
    text = render([run_result("single-shot", resolved=True, unknown_cost_calls=2)])
    assert "anecdotes" in text and "2 call(s) reported no cost" in text and "approves its own plan" not in text
    assert "approves its own plan" in render([run_result("auto-mate")])
    assert render([]) == "No runs recorded."


def test_older_results_without_a_revision_still_load_and_are_reported_as_unknown(tmp_path):
    line = json.loads(run_result("a").model_dump_json())
    del line["revision"]
    path = tmp_path / "results.jsonl"
    path.write_text(json.dumps(line) + "\n")
    assert load_results(path)[0].revision is None
    assert "unknown (1 run(s))" in render(load_results(path))


def test_the_report_lists_every_code_revision_and_warns_about_uncommitted_ones():
    text = render([run_result("a", revision="aaa1111"), run_result("a", task="u", revision="aaa1111"), run_result("a", task="v", revision="bbb2222+dirty")])
    assert "aaa1111 (2 run(s)), bbb2222+dirty (1 run(s))" in text and "cannot be reproduced from the commit" in text
    assert "cannot be reproduced" not in render([run_result("a", revision="aaa1111")])
    assert "approves its own plan" in render([run_result("auto-mate@variant")])  # a labelled loop is still the loop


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
    assert out.exit_code == 2 and "max-total-usd" in plain(out.output)  # typer colours its usage errors when GITHUB_ACTIONS is set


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


def test_run_checks_the_loop_config_and_label_before_spending_anything(tmp_path, monkeypatch):
    monkeypatch.setattr(evals_cli, "make_executor", lambda cfg: FakeExecutor())
    corpus = mini_corpus(tmp_path)
    unknown_key = tmp_path / "unknown-key.yaml"
    unknown_key.write_text("routing: {surprise: 1}\n")
    not_a_mapping = tmp_path / "list.yaml"
    not_a_mapping.write_text("- not\n- a mapping\n")
    base = ["run", "--out", str(tmp_path / "o"), "--max-total-usd", "5", "--corpus", str(corpus), "--yes"]  # a cap above the default per-run cap
    for extra, message in (
        (["--loop-config", str(unknown_key)], "invalid configuration"),
        (["--loop-config", str(not_a_mapping)], "top level must be a mapping"),
        (["--loop-config", str(tmp_path / "missing.yaml")], "--loop-config"),
        (["--label", "bad label/../x"], "--label may use"),
    ):
        out = runner.invoke(evals_cli.app, [*base, *extra])
        assert out.exit_code == 1 and message in out.output and not (tmp_path / "o").exists(), (extra, out.output)


def test_run_with_a_loop_config_runs_the_loop_as_a_named_variant_and_shows_what_differs(tmp_path, monkeypatch):
    executor = FakeExecutor(plan_step(), implement(), review())
    monkeypatch.setattr(evals_cli, "make_executor", lambda cfg: executor)
    config = tmp_path / "effort-low.yaml"
    config.write_text("routing: {tiers: {standard: {effort: low}}}\n")
    out = runner.invoke(evals_cli.app, ["run", "--out", str(tmp_path / "o"), "--max-total-usd", "3", "--corpus", str(mini_corpus(tmp_path)), "--arms", "auto-mate", "--loop-config", str(config), "--yes"])
    assert out.exit_code == 0, out.output
    assert "runs as 'effort-low' with these config overrides" in out.output and "effort: low" in out.output  # the confirmation shows what differs
    assert "auto-mate@effort-low" in out.output and "Code revision(s):" in out.output
    meta = json.loads((tmp_path / "o" / "meta.json").read_text())
    assert meta["settings"]["label"] == "effort-low" and meta["settings"]["loop_config"] == {"routing": {"tiers": {"standard": {"effort": "low"}}}}


def test_the_normal_arm_is_opt_in_warns_about_what_it_runs_and_is_guarded_like_the_other_real_engines(tmp_path, monkeypatch):
    base = ["--out", str(tmp_path / "o"), "--max-total-usd", "5", "--corpus", str(mini_corpus(tmp_path)), "--yes"]
    monkeypatch.setattr(evals_cli, "make_executor", lambda cfg: FakeExecutor())  # a test double for the product engine
    harmless = lambda cfg: NormalSessionExecutor(ClaudeConfig(executable="/nonexistent/claude"), cfg.routing)  # noqa: E731 - nothing real can run
    monkeypatch.setattr(evals_cli, "real_normal_executor", harmless)
    monkeypatch.setattr(evals_cli, "make_normal_executor", harmless)  # the same object, so the guard still treats it as the real engine
    refused = runner.invoke(evals_cli.app, ["run", *base, "--arms", "normal"])
    assert refused.exit_code == 1 and "refusing to start real model runs" in refused.output and not (tmp_path / "o").exists()

    monkeypatch.setattr(evals_cli, "make_normal_executor", lambda cfg: FakeExecutor(solve))  # a test double: allowed
    ran = runner.invoke(evals_cli.app, ["run", *base, "--arms", "normal"])
    assert ran.exit_code == 0, ran.output
    assert "runs the repository's own hooks and CLAUDE.md" in ran.output and "greet-feature / normal / rep 0: resolved" in ran.output

    plan = runner.invoke(evals_cli.app, ["run", "--out", str(tmp_path / "d"), "--max-total-usd", "5", "--corpus", str(mini_corpus(tmp_path / "d"))], input="n\n")
    assert "arms [single-shot, retry, auto-mate]" in plan.output  # without --arms the normal arm is not among them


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
