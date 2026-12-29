"""An eval corpus: tasks that each carry a starting repository, hidden grading files and a reference solution.

A corpus is trusted input. Its checks run as you (like your own test suite) and its repositories are handed to an agent,
so only load corpora you wrote or reviewed."""

from __future__ import annotations

import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import yaml
from pydantic import Field, ValidationError

from auto_mate import git
from auto_mate.config import CheckConfig, VerificationConfig
from auto_mate.errors import ConfigError
from auto_mate.models import CheckResult, Model, RunStatus
from auto_mate.verification import run_checks

_IDENTITY = ["-c", "user.name=auto-mate-eval", "-c", "user.email=eval@example.invalid"]  # per command: never touches your git config


class TaskSpec(Model):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,58}$")
    kind: Literal["feature", "bug"]
    description: str = Field(min_length=10)
    acceptance_criteria: list[str] = Field(default_factory=list, max_length=10)
    checks: list[CheckConfig] = Field(min_length=1)  # what an agent may run, and the grader once the hidden files are added
    timeout_seconds: int = Field(default=120, ge=1)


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


def _passed(results: list[CheckResult]) -> bool:
    return all(r.status is RunStatus.SUCCEEDED for r in results if r.required)


def grade(task: CorpusTask, workdir: Path, out_dir: Path) -> Grade:
    config = task.verification()
    visible = run_checks(config, workdir, out_dir / "visible")
    overlay(task.hidden_dir, workdir)
    hidden = run_checks(config, workdir, out_dir / "hidden")
    failing = next((r for r in hidden if r.required and r.status is not RunStatus.SUCCEEDED), None)
    return Grade(visible_ok=_passed(visible), resolved=_passed(hidden), tail=failing.output_tail if failing else "")


def validate_task(task: CorpusTask, scratch: Path) -> list[str]:
    """What would make a task meaningless: it must be unsolved at the start and solved by its reference solution."""
    problems = []
    before = grade(task, materialize(task, scratch / "before"), scratch / "before-grade")
    if not before.visible_ok:
        problems.append("the visible checks already fail on the starting repository")
    if before.resolved:
        problems.append("the hidden checks already pass on the starting repository (nothing to solve)")
    fixed = materialize(task, scratch / "after")
    overlay(task.solution_dir, fixed)
    after = grade(task, fixed, scratch / "after-grade")
    if not after.visible_ok:
        problems.append("the visible checks fail with the reference solution")
    if not after.resolved:
        problems.append("the hidden checks fail with the reference solution: " + after.tail.strip()[-300:])
    return problems
