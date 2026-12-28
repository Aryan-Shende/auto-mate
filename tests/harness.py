"""Shared scaffolding for end-to-end tests: a real git repo, real worktrees, real check
subprocesses, and a scripted agent. Only the AI engine is faked."""

from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml

from fakes import FakeExecutor, result
from loop_engineering.executors.base import ExecutionRequest, ExecutionResult
from loop_engineering.home import Home
from loop_engineering.orchestrator import Orchestrator
from loop_engineering.session import Session, open_session

TASK = "Add a greet(name) function to the pkg package"
CRITERIA = ["greet(name) returns 'Hello, <name>'", "greet has an automated test"]
CHECK = {"name": "tests", "kind": "test", "command": [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]}

GOOD = "def greet(name):\n    return f'Hello, {name}'\n"
BAD = "def greet(name):\n    return 'Hi ' + name\n"
TEST = "from pkg.greet import greet\n\n\ndef test_greet():\n    assert greet('Ada') == 'Hello, Ada'\n"

PLAN = {
    "summary": "Add pkg/greet.py with a test",
    "acceptance_criteria": CRITERIA,
    "steps": [{"description": "write greet()", "files": ["pkg/greet.py"], "complexity": "medium"}],
    "overall_complexity": "medium",
}
REPORT = {"summary": "Implemented greet() and a test", "files_changed": ["pkg/greet.py", "tests/test_greet.py"]}


def write_project_config(home: Home, repo: Path, **cfg_overrides: Any) -> None:
    """Checks live in config and are never guessed, so every test project declares its own."""
    project = home.project(repo)
    project.ensure()
    cfg: dict[str, Any] = {"verification": {"checks": [CHECK]}}
    for key, value in cfg_overrides.items():
        cfg.setdefault(key, {}).update(value)
    project.config_path.write_text(yaml.safe_dump(cfg))


def make_session(home: Home, repo: Path, **cfg_overrides: Any) -> Session:
    write_project_config(home, repo, **cfg_overrides)
    return open_session(home, repo)


def make_orchestrator(home: Home, repo: Path, executor: FakeExecutor, **cfg_overrides: Any) -> Orchestrator:
    return Orchestrator(make_session(home, repo, **cfg_overrides), executor)


def plan_step() -> ExecutionResult:
    return result(PLAN)


def implement(code: str = GOOD, *, with_test: bool = True) -> Callable[[ExecutionRequest], ExecutionResult]:
    """An implementer that really edits the worktree it was given."""

    def step(request: ExecutionRequest) -> ExecutionResult:
        (request.cwd / "pkg" / "greet.py").write_text(code)
        if with_test:
            (request.cwd / "tests" / "test_greet.py").write_text(TEST)
        return result(REPORT)

    return step


def review(*, met: bool = True, score: float = 95, findings: list[dict[str, Any]] | None = None) -> ExecutionResult:
    return result(
        {
            "summary": "reviewed",
            "criteria": [{"criterion": c, "met": met, "evidence": f"evidence: {c}"} for c in CRITERIA],
            "findings": findings or [],
            "scores": {k: score for k in ("acceptance_criteria", "regression_safety", "code_quality", "documentation")},
        }
    )


def critical(message: str = "greet() does not return the required greeting") -> dict[str, Any]:
    return {"severity": "critical", "message": message, "file": "pkg/greet.py",
            "expected": "'Hello, Ada'", "actual": "'Hi Ada'", "suggestion": "return f'Hello, {name}'"}  # fmt: skip
