"""Safe Git operations: validation, worktree isolation, inspection, local commit.

Nothing here pushes, merges, resets or touches the user's checkout. The only writes to
the source repository are ``git worktree add/remove`` and ``git branch -D`` of a task
branch the platform itself created.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from loop_engineering.errors import GitError, IsolationError
from loop_engineering.models import GitSnapshot

_STRIPPED_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY")


def _env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _STRIPPED_ENV}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_PAGER="cat", LC_ALL="C")
    return env


def git(args: list[str], cwd: Path, *, check: bool = True, timeout: int = 120) -> str:
    try:
        proc = subprocess.run(  # noqa: S603 - argv array, never a shell
            ["git", *args], cwd=cwd, env=_env(), capture_output=True, text=True, timeout=timeout, check=False
        )
    except FileNotFoundError as exc:
        raise GitError("git is not installed or not on PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise GitError(f"`git {' '.join(args)}` timed out after {timeout}s") from exc
    if check and proc.returncode != 0:
        raise GitError(f"`git {' '.join(args)}` failed: {(proc.stderr or proc.stdout).strip()}")
    return proc.stdout


# ------------------------------------------------------------- validation


def repo_root(path: Path) -> Path:
    """Resolve a user-supplied path to the top of a usable git repository, or explain why not."""
    if not path.exists():
        raise IsolationError(f"repository path does not exist: {path}")
    if not path.is_dir():
        raise IsolationError(f"repository path is not a directory: {path}")
    probe = subprocess.run(  # noqa: S603
        ["git", "rev-parse", "--show-toplevel"], cwd=path, env=_env(), capture_output=True, text=True, check=False
    )
    if probe.returncode != 0:
        raise IsolationError(
            f"{path} is not inside a git repository. Isolation needs git worktrees; "
            "run `git init` and make an initial commit first."
        )
    root = Path(probe.stdout.strip()).resolve()
    if git(["rev-parse", "--is-bare-repository"], root).strip() == "true":
        raise IsolationError(f"{root} is a bare repository")
    if subprocess.run(  # noqa: S603
        ["git", "rev-parse", "--verify", "-q", "HEAD"], cwd=root, env=_env(), capture_output=True, check=False
    ).returncode != 0:
        raise IsolationError(f"{root} has no commits yet; make an initial commit so a base revision exists")
    return root


def head_sha(repo: Path) -> str:
    return git(["rev-parse", "HEAD"], repo).strip()


def current_branch(path: Path) -> str:
    return git(["rev-parse", "--abbrev-ref", "HEAD"], path).strip()


def status_lines(path: Path) -> list[str]:
    return [line for line in git(["status", "--porcelain=v1", "--untracked-files=all"], path).splitlines() if line]


def require_clean(repo: Path) -> None:
    dirty = status_lines(repo)
    if dirty:
        shown = "\n  ".join(dirty[:10]) + ("\n  ..." if len(dirty) > 10 else "")
        raise IsolationError(
            f"{repo} has uncommitted changes; the platform will not start on top of unsaved work "
            f"(it works from the committed HEAD in an isolated worktree).\n  {shown}\n"
            "Commit or stash them, then run again."
        )


def read_committed_file(repo: Path, rev: str, relpath: str) -> str | None:
    """Content of ``relpath`` at ``rev`` (None if absent). Reads history, so the working tree cannot change it."""
    proc = subprocess.run(  # noqa: S603
        ["git", "show", f"{rev}:{relpath}"], cwd=repo, env=_env(), capture_output=True, text=True, check=False
    )
    return proc.stdout if proc.returncode == 0 else None


# --------------------------------------------------------------- worktrees


def create_worktree(repo: Path, worktree: Path, branch: str, base_sha: str) -> None:
    if worktree.exists():
        raise IsolationError(f"worktree path already exists: {worktree}")
    if git(["rev-parse", "--verify", "-q", f"refs/heads/{branch}"], repo, check=False).strip():
        raise IsolationError(f"branch {branch!r} already exists in {repo}")
    worktree.parent.mkdir(parents=True, exist_ok=True)
    git(["worktree", "add", "-b", branch, str(worktree), base_sha], repo)


def branch_has_commits(repo: Path, branch: str, base_sha: str) -> bool:
    """True if ``branch`` holds commits beyond ``base_sha`` (e.g. an approved, committed result)."""
    if not git(["rev-parse", "--verify", "-q", f"refs/heads/{branch}"], repo, check=False).strip():
        return False
    return git(["rev-list", "--count", f"{base_sha}..{branch}"], repo).strip() != "0"


def remove_worktree(repo: Path, worktree: Path, branch: str, base_sha: str, *, force: bool) -> bool:
    """Remove the task worktree. The branch is deleted only if it holds no commits beyond its base
    (or ``force``), so approved, committed work is never dropped. Returns True if the branch was deleted."""
    if worktree.exists():
        if status_lines(worktree) and not force:
            raise IsolationError(
                f"worktree {worktree} has uncommitted changes; review/commit them or pass --force to discard"
            )
        git(["worktree", "remove", "--force", str(worktree)], repo)
    git(["worktree", "prune"], repo)
    if force or not branch_has_commits(repo, branch, base_sha):
        git(["branch", "-D", branch], repo, check=False)
        return True
    return False


# -------------------------------------------------------------- inspection


def snapshot(worktree: Path, base_sha: str) -> GitSnapshot:
    # Intent-to-add makes brand-new files show up in `git diff` (for our stat and for the verifier agent,
    # which inspects `git diff` itself). It only touches the task worktree's index, respects .gitignore,
    # and stages no content.
    git(["add", "--intent-to-add", "--all"], worktree)
    lines = status_lines(worktree)
    files = sorted({line[3:].split(" -> ")[-1].strip('"') for line in lines})
    return GitSnapshot(
        status="\n".join(lines),
        diff_stat=git(["diff", "--stat", base_sha], worktree).strip(),
        files_changed=files,
        has_changes=bool(lines) or bool(git(["diff", "--name-only", base_sha], worktree).strip()),
    )


# ------------------------------------------------------------------ commit


def commit_all(repo: Path, worktree: Path, branch: str, message: str) -> str:
    """Commit everything in the task worktree. Refuses anywhere but the platform's own task branch."""
    if worktree.resolve() == repo.resolve():
        raise IsolationError("refusing to commit in the user's own checkout")
    if current_branch(worktree) != branch:
        raise IsolationError(f"worktree is on {current_branch(worktree)!r}, expected task branch {branch!r}")
    git(["add", "-A"], worktree)
    git(["commit", "-m", message], worktree)
    return git(["rev-parse", "HEAD"], worktree).strip()
