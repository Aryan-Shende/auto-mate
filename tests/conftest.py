from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

from loop_engineering.config import Config, build_config
from loop_engineering.home import Home, Project
from loop_engineering.models import Task
from loop_engineering.store import Store

_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def plain(text: str) -> str:
    """CLI output as plain text. typer forces coloured help when GITHUB_ACTIONS/FORCE_COLOR is set (at import time),
    so assertions on --help must not depend on whether escape codes are present."""
    return _ANSI.sub("", text)


PYTEST_CHECK = {"name": "tests", "kind": "test", "command": ["pytest", "-q"]}


@pytest.fixture(autouse=True)
def _reset_logging():
    """CLI/session setup attaches handlers to the package logger; never let them outlive a test."""
    yield
    import logging
    logging.getLogger("loop_engineering").handlers.clear()


@pytest.fixture
def home(tmp_path: Path) -> Home:
    h = Home(tmp_path / "home")
    h.init()
    return h


@pytest.fixture
def cfg() -> Config:
    return build_config({"verification": {"checks": [PYTEST_CHECK]}})


@pytest.fixture
def project(home: Home, tmp_path: Path) -> Project:
    repo = tmp_path / "repo"
    repo.mkdir()
    p = home.project(repo)
    p.ensure()
    return p


@pytest.fixture
def store(project: Project) -> Store:
    s = Store(project.db_path)
    yield s
    s.close()


def run_git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def git_repo(tmp_path: Path) -> Path:
    """A real committed repository with a tiny Python package."""
    repo = tmp_path / "target"
    (repo / "pkg").mkdir(parents=True)
    (repo / "pkg" / "__init__.py").write_text("")
    (repo / "pkg" / "core.py").write_text("def add(a, b):\n    return a + b\n")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_core.py").write_text("from pkg.core import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n")
    (repo / ".gitignore").write_text("__pycache__/\n.pytest_cache/\n")
    (repo / "README.md").write_text("# target\n")
    run_git(tmp_path, "init", "-q", "-b", "main", str(repo))
    run_git(repo, "config", "user.email", "test@example.com")
    run_git(repo, "config", "user.name", "Test")
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", "initial")
    return repo


def make_task(task_id: str = "t1", **overrides) -> Task:
    data = {
        "task_id": task_id,
        "repository_path": "/tmp/repo",
        "task_description": "Add a greeting function to the library",
        "acceptance_criteria": ["greet() returns a string"],
    }
    return Task(**{**data, **overrides})
