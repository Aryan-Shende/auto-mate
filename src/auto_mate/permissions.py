"""Turn configured role policies into concrete Claude tool allow/deny lists.

Agents run with ``--permission-mode dontAsk``: anything not allowed here is denied and no
agent can request more. The deny list is a platform constant, not configurable.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from auto_mate.config import Config
from auto_mate.errors import ConfigError
from auto_mate.models import AgentRole

_DENIED_COMMANDS = (
    "git push", "git merge", "git commit", "git reset", "git checkout", "git switch", "git rebase",
    "git branch", "git worktree", "git clean", "git config", "git remote", "git fetch", "git pull",
    "curl", "wget", "ssh", "scp", "sudo", "rm -rf",
)  # fmt: skip
# `git diff --output=PATH` is a write primitive hiding inside an otherwise read-only command.
ALWAYS_DENY = [*(f"Bash({c} *)" for c in _DENIED_COMMANDS), "Bash(git * --output*)"]


# Verified against Claude Code 2.1.220: a bare `Read`/`Write`/`Edit` allow rule is NOT confined to the working
# directory (absolute paths work), but `Name(./**)` is: absolute paths, `../` and symlink escapes are all denied.
# A bare `Grep`/`Glob` rule can search outside it, so those get no rule of their own and are governed by `Read(./**)`.
# Also live-verified (2.1.220, dontAsk): an absolute `Read(//abs/dir/**)` rule additionally allows files and images in exactly
# that directory, while a sibling directory, `dir/../sibling` and a symlink in `dir` that points outside it are all denied.
SCOPED_FILE_TOOLS = ("Read", "Edit", "Write", "MultiEdit", "NotebookEdit")
WORKTREE_ONLY = "./**"


@dataclass(frozen=True)
class ToolPolicy:
    offered: list[str]  # built-in tools the agent can see
    allow: list[str]  # permission rules: everything else is denied
    deny: list[str]


def tools_for(role: AgentRole, cfg: Config, read_dir: Path | None = None) -> ToolPolicy:
    """``read_dir`` is the one directory outside the worktree a role may read (a ticket's evidence images): a single
    absolute, read-only rule for exactly that directory, never a wider one. It depends on the task, never on the model."""
    perms = getattr(cfg.permissions, role.value)
    bash = list(perms.allowed_bash)
    if role is AgentRole.IMPLEMENTER:
        for check in cfg.verification.checks:  # the implementer may run the project's own checks
            cmd = " ".join(check.command)
            bash += [f"Bash({cmd})", f"Bash({cmd} *)"]
    allow = [f"{t}({WORKTREE_ONLY})" if t in SCOPED_FILE_TOOLS else t for t in perms.allowed_tools if t not in ("Grep", "Glob")]
    if read_dir is not None and "Read" in perms.allowed_tools:
        path = read_dir.resolve().as_posix()
        if not path.startswith("/") or any(c in path for c in "*?[]{}\\"):
            raise ConfigError(f"cannot grant read access to {path}: its path contains characters that are special in permission rules")
        allow.append(f"Read(/{path}/**)")  # `//path` is how Claude Code spells an absolute path in a rule
    offered = [*perms.allowed_tools, *(["Bash"] if bash else [])]
    return ToolPolicy(
        offered=list(dict.fromkeys(offered)), allow=list(dict.fromkeys([*allow, *bash])), deny=list(ALWAYS_DENY)
    )
