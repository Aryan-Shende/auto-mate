"""Composition root for one project: resolve the repo, register it, layer its config, open its DB."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from loop_engineering import git
from loop_engineering.config import Config, load_config
from loop_engineering.errors import ConfigError, NotFoundError
from loop_engineering.home import Home, Project
from loop_engineering.logs import setup_logging
from loop_engineering.store import Store

REPO_CONFIG_NAME = ".loop-engineering.yaml"


@dataclass
class Session:
    home: Home
    project: Project
    repo: Path
    cfg: Config
    store: Store
    newly_registered: bool

    def close(self) -> None:
        self.store.close()


def _repo_overrides(repo: Path) -> dict[str, Any] | None:
    """The repo's committed config at HEAD. The working tree is ignored, so neither the user's
    uncommitted edits nor an agent's changes in a worktree can alter verification."""
    text = git.read_committed_file(repo, "HEAD", REPO_CONFIG_NAME)
    if text is None:
        return None
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"{REPO_CONFIG_NAME} at HEAD: invalid YAML: {exc}") from exc
    if data is not None and not isinstance(data, dict):
        raise ConfigError(f"{REPO_CONFIG_NAME} at HEAD: top level must be a mapping")
    return data


def load_project_config(home: Home, repo_path: Path) -> tuple[Path, Project, Config]:
    """Validate the repo and layer its config. No side effects: nothing is created or registered."""
    repo = git.repo_root(repo_path)
    project = home.project(repo)
    cfg = load_config(
        global_path=home.config_path, project_path=project.config_path, repo_overrides=_repo_overrides(repo)
    )
    return repo, project, cfg


def open_session(home: Home, repo_path: Path, *, register: bool = True) -> Session:
    """Opens the project's DB. With ``register=False`` (read-only commands) an unknown project is an
    error rather than a silently created one. Does not require runnable verification config."""
    repo, project, cfg = load_project_config(home, repo_path)
    if register:
        new = project.ensure()
    elif not project.is_registered:
        raise NotFoundError(f"no tasks have been run against {repo} yet; start one with `loop-engineering run`")
    else:
        new = False
    setup_logging(cfg.logging, project.log_path)
    return Session(home=home, project=project, repo=repo, cfg=cfg, store=Store(project.db_path), newly_registered=new)
