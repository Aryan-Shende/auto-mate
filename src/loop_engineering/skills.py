"""Install the packaged Claude Code skill(s) into a skills directory."""

from __future__ import annotations

from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Literal

from loop_engineering.errors import ConfigError

SKILL_NAME = "ask-to-develop-a-feature"


def default_skills_dir() -> Path:
    return Path.home() / ".claude" / "skills"


def packaged_skill() -> str:
    return (resources.files("loop_engineering") / "skills" / SKILL_NAME / "SKILL.md").read_text()


@dataclass(frozen=True)
class Installed:
    path: Path
    status: Literal["installed", "updated", "up-to-date"]


def install_skill(skills_dir: Path | None = None, *, force: bool = False) -> Installed:
    """Copy SKILL.md into ``<skills_dir>/ask-to-develop-a-feature/``. A different existing file is never
    overwritten without ``force``: it may be one you edited."""
    dest = (skills_dir or default_skills_dir()).expanduser() / SKILL_NAME / "SKILL.md"
    source = packaged_skill()
    existed = dest.exists()
    if existed:
        if dest.read_text() == source:
            return Installed(dest, "up-to-date")
        if not force:
            raise ConfigError(
                f"{dest} already exists and differs from the packaged skill (you edited it, or it is from another version). "
                "Re-run with --force to overwrite it."
            )
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(source)
    return Installed(dest, "updated" if existed else "installed")
