"""Platform home and per-project storage layout.

Each project (one registered git repository) owns a private directory: its own
SQLite DB, runtime reports, worktrees, config and notes. Nothing is shared across
projects, so context can never leak between them.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path

from loop_engineering.config import Config, default_config_yaml
from loop_engineering.errors import NotFoundError
from loop_engineering.locks import is_locked

ENV_HOME = "LOOP_ENGINEERING_HOME"
_PROJECT_FILE = "project.json"


class Project:
    def __init__(self, directory: Path, repo_path: Path) -> None:
        self.dir = directory
        self.repo_path = repo_path
        self.slug = directory.name

    @property
    def db_path(self) -> Path:
        return self.dir / "loop.db"

    @property
    def config_path(self) -> Path:
        return self.dir / "config.yaml"

    @property
    def notes_path(self) -> Path:
        return self.dir / "context" / "notes.md"

    @property
    def log_path(self) -> Path:
        return self.dir / "loop.log"

    @property
    def tickets_dir(self) -> Path:
        return self.dir / "tickets"

    def runtime_root(self, cfg: Config) -> Path:
        return (cfg.storage.runtime_root or self.dir / "runtime").expanduser()

    def worktree_root(self, cfg: Config) -> Path:
        return (cfg.storage.worktree_root or self.dir / "worktrees").expanduser()

    def task_dir(self, cfg: Config, task_id: str) -> Path:
        return self.runtime_root(cfg) / "tasks" / task_id

    @property
    def is_registered(self) -> bool:
        return (self.dir / _PROJECT_FILE).exists()

    def ensure(self) -> bool:
        """Create the project directory. Returns True when newly registered."""
        marker = self.dir / _PROJECT_FILE
        new = not self.is_registered
        (self.dir / "context").mkdir(parents=True, exist_ok=True)
        if new:
            marker.write_text(
                json.dumps(
                    {"repo_path": str(self.repo_path), "registered_at": datetime.now(UTC).isoformat()}
                )
            )
        return new


class Home:
    def __init__(self, root: Path | None = None) -> None:
        self.root = (root or Path(os.environ.get(ENV_HOME) or Path.home() / ".loop-engineering")).expanduser()

    @property
    def config_path(self) -> Path:
        return self.root / "config.yaml"

    @property
    def projects_dir(self) -> Path:
        return self.root / "projects"

    @property
    def locks_dir(self) -> Path:
        return self.root / "locks"

    def task_lock_path(self, project: Project, task_id: str) -> Path:
        return self.locks_dir / f"{project.slug}__{task_id}.lock"

    def live_task_count(self) -> int:
        """Tasks with a live process anywhere in this home (a held task lock = alive)."""
        live = 0
        for path in self.locks_dir.glob("*.lock"):
            if is_locked(path):
                live += 1
            else:
                path.unlink(missing_ok=True)
        return live

    def init(self) -> bool:
        """Create the home and default config. Returns True if the config was newly written."""
        self.projects_dir.mkdir(parents=True, exist_ok=True)
        if self.config_path.exists():
            return False
        self.config_path.write_text(default_config_yaml())
        return True

    def project(self, repo_root: Path) -> Project:
        resolved = repo_root.resolve()
        name = re.sub(r"[^A-Za-z0-9._-]", "-", resolved.name) or "repo"
        digest = hashlib.sha1(str(resolved).encode()).hexdigest()[:8]
        return Project(self.projects_dir / f"{name}-{digest}", resolved)

    def projects(self) -> list[Project]:
        found = []
        for marker in sorted(self.projects_dir.glob(f"*/{_PROJECT_FILE}")):
            meta = json.loads(marker.read_text())
            found.append(Project(marker.parent, Path(meta["repo_path"])))
        return found

    def find(self, slug: str) -> Project:
        for project in self.projects():
            if project.slug == slug:
                return project
        raise NotFoundError(f"no project {slug!r}; run `loop-engineering project list`")
