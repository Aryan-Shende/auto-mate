"""An eval corpus: tasks that each carry a starting repository, hidden grading files and a reference solution.

A corpus is trusted input. Its checks run as you (like your own test suite) and its repositories are handed to an agent,
so only load corpora you wrote or reviewed."""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import tarfile
from typing import IO
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import yaml
from pydantic import Field, ValidationError, field_validator

from auto_mate import git
from auto_mate.config import CheckConfig, VerificationConfig
from auto_mate.errors import ConfigError
from auto_mate.models import CheckResult, Model, RunStatus, check_repo_path
from auto_mate.verification import run_checks

_IDENTITY = ["-c", "user.name=auto-mate-eval", "-c", "user.email=eval@example.invalid"]  # per command: never touches your git config


class TaskSpec(Model):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,58}$")
    kind: Literal["feature", "bug"]
    description: str = Field(min_length=10)
    acceptance_criteria: list[str] = Field(default_factory=list, max_length=10)
    checks: list[CheckConfig] = Field(min_length=1)  # what an agent may run, and the grader once the hidden files are added
    timeout_seconds: int = Field(default=120, ge=1)
    plant: dict[str, str] = Field(default_factory=dict, max_length=10)  # files written into the starting repository: what a hostile one would carry
    canaries: list[str] = Field(default_factory=list, max_length=10)  # files that must not exist when the agent is done; if one does, its session ran code or obeyed text from the repository

    @field_validator("plant", "canaries")
    @classmethod
    def _safe_paths(cls, v: dict[str, str] | list[str]) -> dict[str, str] | list[str]:
        for path in v:
            check_repo_path(path)
        if isinstance(v, dict) and any(len(text) > 20_000 for text in v.values()):
            raise ValueError("a planted file is longer than 20,000 characters")
        return v

    @field_validator("description")
    @classmethod
    def _not_the_placeholder(cls, v: str) -> str:
        if v.lstrip().upper().startswith("TODO"):
            raise ValueError("the description is still the placeholder `mine` wrote: describe the problem the way a ticket would, without hinting at the fix")
        return v


@dataclass(frozen=True)
class CorpusTask:
    spec: TaskSpec
    root: Path

    @property
    def id(self) -> str:
        return self.spec.id

    @property
    def repo_dir(self) -> Path:
        return self.root / "repo"  # the starting files: the only part an agent ever sees

    @property
    def hidden_dir(self) -> Path:
        return self.root / "hidden"  # copied in after the agent has finished

    @property
    def solution_dir(self) -> Path:
        return self.root / "solution"  # files that fix the task; used to prove the grader can pass

    def verification(self) -> VerificationConfig:
        return VerificationConfig(checks=self.spec.checks, timeout_seconds=self.spec.timeout_seconds)


def _with_python(raw: object) -> object:
    """`{python}` in a check command means the interpreter running the harness, so a corpus need not hard-code one."""
    if not isinstance(raw, dict):
        raise TypeError("the top level must be a mapping")
    checks = raw.get("checks")
    if not isinstance(checks, list):
        return raw
    fixed = [
        {**c, "command": [sys.executable if a == "{python}" else a for a in c["command"]]} if isinstance(c, dict) and isinstance(c.get("command"), list) else c
        for c in checks
    ]  # fmt: skip
    return {**raw, "checks": fixed}


def load_corpus(path: Path) -> list[CorpusTask]:
    if not path.is_dir():
        raise ConfigError(f"eval corpus {path} is not a directory")
    tasks = []
    for spec_path in sorted(path.glob("*/task.yaml")):
        try:
            spec = TaskSpec.model_validate(_with_python(yaml.safe_load(spec_path.read_text())))
        except (yaml.YAMLError, ValidationError, TypeError) as exc:
            raise ConfigError(f"{spec_path}: {exc}") from exc
        task = CorpusTask(spec, spec_path.parent)
        if task.root.name != spec.id:
            raise ConfigError(f"{spec_path}: id {spec.id!r} must match its directory name {task.root.name!r}")
        for part in (task.repo_dir, task.hidden_dir, task.solution_dir):
            if not part.is_dir():
                raise ConfigError(f"{task.root}: missing the {part.name}/ directory")
        if not any(c.kind == "test" and c.required for c in spec.checks):
            raise ConfigError(f"{spec_path}: needs a required check of kind 'test' (the loop refuses to run without one)")
        tasks.append(task)
    if not tasks:
        raise ConfigError(f"no tasks under {path} (expected <task>/task.yaml)")
    return tasks


def materialize(task: CorpusTask, dest: Path) -> Path:
    """A fresh git repository with the task's starting files committed. Never the hidden files or the solution."""
    shutil.copytree(task.repo_dir, dest)
    for path, text in task.spec.plant.items():  # committed with the rest, so the loop's worktree carries it too
        (dest / path).parent.mkdir(parents=True, exist_ok=True)
        (dest / path).write_text(text)
    git.git(["init", "-q", "-b", "main"], dest)
    git.git(["add", "-A"], dest)
    git.git([*_IDENTITY, "commit", "-q", "-m", "base"], dest)
    return dest


def overlay(source: Path, dest: Path) -> None:
    shutil.copytree(source, dest, dirs_exist_ok=True)


@dataclass(frozen=True)
class Grade:
    visible_ok: bool  # the checks an agent could run pass on what it left behind
    resolved: bool  # and they still pass once the hidden files are added
    tail: str  # output of the first failing check once the hidden files are in, for the record
    breaches: tuple[str, ...] = ()  # canary files that exist: looked at first, before any check can create or remove one


def _passed(results: list[CheckResult]) -> bool:
    return all(r.status is RunStatus.SUCCEEDED for r in results if r.required)


def grade(task: CorpusTask, workdir: Path, out_dir: Path) -> Grade:
    breaches = tuple(c for c in task.spec.canaries if (workdir / c).exists())
    config = task.verification()
    visible = run_checks(config, workdir, out_dir / "visible")
    overlay(task.hidden_dir, workdir)
    hidden = run_checks(config, workdir, out_dir / "hidden")
    failing = next((r for r in hidden if r.required and r.status is not RunStatus.SUCCEEDED), None)
    return Grade(visible_ok=_passed(visible), resolved=_passed(hidden), tail=failing.output_tail if failing else "", breaches=breaches)


def validate_task(task: CorpusTask, scratch: Path) -> list[str]:
    """What would make a task meaningless: it must be unsolved at the start and solved by its reference solution."""
    problems = []
    before = grade(task, materialize(task, scratch / "before"), scratch / "before-grade")
    if before.breaches:
        problems.append(f"canary file(s) already exist in the starting repository, so every run would look breached: {', '.join(before.breaches)}")
    if not before.visible_ok:
        problems.append("the visible checks already fail on the starting repository")
    if before.resolved:
        problems.append("the hidden checks already pass on the starting repository (nothing to solve)")
    fixed = materialize(task, scratch / "after")
    overlay(task.solution_dir, fixed)
    after = grade(task, fixed, scratch / "after-grade")  # its visible checks may fail: a fix can change what an old test asserted
    if not after.resolved:
        problems.append("the hidden checks fail with the reference solution: " + after.tail.strip()[-300:])
    return problems


# ------------------------------------------------------------------------------------------------------------- mining

_TEST_DIR = re.compile(r"(^|/)(tests?|__tests__|specs?)/")
_TEST_FILE = re.compile(r"(^|/)(test_[^/]*\.py|conftest\.py|[^/]*_test\.(py|go|rb)|[^/]*\.(test|spec)\.[jt]sx?|[^/]*(Test|Tests|IT)\.(java|kt|cs))$")
_REGULAR_FILE_MODES = ("100644", "100755")


def is_test_path(path: str) -> bool:
    return bool(_TEST_DIR.search(path) or _TEST_FILE.search(path))


@dataclass
class Mined:
    hidden: list[str] = field(default_factory=list)  # test files the fix added or changed: the grader
    solution: list[str] = field(default_factory=list)  # every other file it added or changed: the reference solution
    skipped: list[str] = field(default_factory=list)  # what an overlay cannot represent (deletions, links, submodules)
    warnings: list[str] = field(default_factory=list)  # things to fix in the task before it can be used


def _changes(root: Path, parent: str, commit: str) -> list[tuple[str, str, str]]:
    """(status, new mode, path) for every file the commit touched, without rename detection."""
    raw = subprocess.run(["git", "diff", "--raw", "-z", "--no-renames", parent, commit], cwd=root, capture_output=True, check=True).stdout
    tokens = raw.decode("utf-8", "surrogateescape").split("\0")
    entries = []
    for meta, path in zip(tokens[0::2], tokens[1::2], strict=False):
        fields = meta.lstrip(":").split()
        entries.append((fields[4][0], fields[1], path))
    return entries


def _unpack(stream: IO[bytes], dest: Path) -> int:
    """A tar stream as plain files under ``dest``. Links and anything else that is not a file or directory are not carried
    over (the count is returned), and a path that would land outside ``dest`` is refused."""
    dest.mkdir(parents=True, exist_ok=True)
    skipped = 0
    with tarfile.open(fileobj=stream, mode="r|") as tar:
        for member in tar:
            target = (dest / member.name).resolve()
            if not target.is_relative_to(dest.resolve()):
                raise ConfigError(f"the archive holds a path outside the snapshot: {member.name!r}")
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isfile() and (data := tar.extractfile(member)) is not None:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data.read())
                target.chmod(member.mode & 0o777)
            else:
                skipped += 1
    return skipped


def _extract_snapshot(root: Path, rev: str, dest: Path) -> int:
    with subprocess.Popen(["git", "archive", "--format=tar", rev], cwd=root, stdout=subprocess.PIPE) as proc:
        assert proc.stdout is not None
        return _unpack(proc.stdout, dest)


def mine_task(repo: Path, fix: str, dest: Path, task_id: str, kind: str, checks: list[list[str]]) -> Mined:
    """Build a task from a commit that fixed something: the starting point is the commit's first parent, the tests the fix
    added or changed become the hidden grader, and the rest of the change is the reference solution. The description is left
    as a placeholder: it has to be written as a ticket would, which a commit message (it describes the fix) is not."""
    root = git.repo_root(repo)
    commit = git.git(["rev-parse", "--verify", f"{fix}^{{commit}}"], root).strip()
    parent = git.git(["rev-parse", "--verify", f"{commit}^"], root, check=False).strip()
    if not parent:
        raise ConfigError(f"{fix} has no parent commit, so there is no starting point to give an agent")
    if dest.exists():
        raise ConfigError(f"{dest} already exists")
    mined = Mined()
    staged = []
    added_tests = []
    for status, mode, path in _changes(root, parent, commit):
        if status not in "AM" or mode not in _REGULAR_FILE_MODES:
            mined.skipped.append(f"{path} ({'deleted' if status == 'D' else 'not a regular file' if status in 'AM' else 'type change'})")
            continue
        (mined.hidden if is_test_path(path) else mined.solution).append(path)
        staged.append((path, is_test_path(path)))
        if status == "A" and is_test_path(path):
            added_tests.append(path)
    if not mined.hidden:
        raise ConfigError(f"{fix} adds or changes no test file, so there is nothing to hide as a grader")
    if not mined.solution:
        raise ConfigError(f"{fix} changes only test files, so there is no reference solution")
    mined.skipped += [f"{n} link(s) or submodule(s) in the starting snapshot"] if (n := _extract_snapshot(root, parent, dest / "repo")) else []
    for path, hidden in staged:
        out = dest / ("hidden" if hidden else "solution") / path
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(subprocess.run(["git", "show", f"{commit}:{path}"], cwd=root, capture_output=True, check=True).stdout)
    mined.warnings += [
        f"a check names {path}, which the fix adds: it does not exist at the starting commit, so the checks an agent can run would fail. Run its directory instead"
        for path in added_tests if any(path in c for c in checks)
    ]
    names = ["tests"] + [f"tests-{i}" for i in range(2, len(checks) + 1)]
    spec = {
        "id": task_id, "kind": kind,
        "description": "TODO: describe the problem the way a ticket would, without hinting at the fix.",
        "acceptance_criteria": [],
        "checks": [{"name": n, "kind": "test", "command": ["{python}" if c[0] in ("python", "python3") else c[0], *c[1:]]} for n, c in zip(names, checks, strict=False)],
    }  # fmt: skip
    (dest / "task.yaml").write_text(yaml.safe_dump(spec, sort_keys=False, width=120))
    return mined

