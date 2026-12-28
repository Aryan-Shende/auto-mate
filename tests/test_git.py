"""Integration tests: git validation and isolation against real repositories."""

from __future__ import annotations

from pathlib import Path

import pytest

from conftest import run_git
from auto_mate import git as g
from auto_mate.errors import IsolationError


def test_invalid_repository_paths_are_rejected_with_reasons(tmp_path: Path):
    with pytest.raises(IsolationError, match="does not exist"):
        g.repo_root(tmp_path / "nope")
    f = tmp_path / "file.txt"
    f.write_text("x")
    with pytest.raises(IsolationError, match="not a directory"):
        g.repo_root(f)
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(IsolationError, match="not inside a git repository"):
        g.repo_root(plain)


def test_repo_without_commits_is_rejected(tmp_path: Path):
    empty = tmp_path / "empty"
    empty.mkdir()
    run_git(empty, "init", "-q")
    with pytest.raises(IsolationError, match="no commits"):
        g.repo_root(empty)


def test_repo_root_resolves_from_a_subdirectory(git_repo: Path):
    assert g.repo_root(git_repo / "pkg") == git_repo.resolve()


def test_dirty_checkout_is_refused_including_untracked_files(git_repo: Path):
    g.require_clean(git_repo)
    (git_repo / "scratch.txt").write_text("wip")
    with pytest.raises(IsolationError, match="uncommitted changes") as exc:
        g.require_clean(git_repo)
    assert "scratch.txt" in str(exc.value)


def test_worktree_is_isolated_from_the_users_checkout(git_repo: Path, tmp_path: Path):
    base = g.head_sha(git_repo)
    wt = tmp_path / "wt"
    g.create_worktree(git_repo, wt, "auto-mate/t1", base)
    (wt / "pkg" / "core.py").write_text("def add(a, b):\n    return b + a\n")
    (wt / "new.py").write_text("x = 1\n")

    assert g.current_branch(git_repo) == "main" and g.status_lines(git_repo) == []
    assert g.current_branch(wt) == "auto-mate/t1"
    snap = g.snapshot(wt, base)
    assert snap.has_changes and snap.files_changed == ["new.py", "pkg/core.py"]
    assert "pkg/core.py" in snap.diff_stat and "new.py" in snap.diff_stat  # new files count in the diff too
    assert "new.py" in run_git(wt, "diff", base, "--stat")  # ...so a reviewer running plain `git diff` sees them
    assert run_git(git_repo, "status", "--porcelain") == ""  # and the user's checkout is still untouched


def test_worktree_refuses_existing_branch_or_path(git_repo: Path, tmp_path: Path):
    base = g.head_sha(git_repo)
    g.create_worktree(git_repo, tmp_path / "wt", "auto-mate/t1", base)
    with pytest.raises(IsolationError, match="already exists"):
        g.create_worktree(git_repo, tmp_path / "wt", "auto-mate/other", base)
    with pytest.raises(IsolationError, match="branch 'auto-mate/t1' already exists"):
        g.create_worktree(git_repo, tmp_path / "wt2", "auto-mate/t1", base)


def test_snapshot_of_untouched_worktree_has_no_changes(git_repo: Path, tmp_path: Path):
    base = g.head_sha(git_repo)
    g.create_worktree(git_repo, tmp_path / "wt", "auto-mate/t1", base)
    assert not g.snapshot(tmp_path / "wt", base).has_changes


def test_commit_lands_on_the_task_branch_only(git_repo: Path, tmp_path: Path):
    base = g.head_sha(git_repo)
    wt = tmp_path / "wt"
    g.create_worktree(git_repo, wt, "auto-mate/t1", base)
    (wt / "new.py").write_text("x = 1\n")
    sha = g.commit_all(git_repo, wt, "auto-mate/t1", "Add new.py")
    assert sha != base and run_git(wt, "rev-parse", "auto-mate/t1") == sha
    assert g.head_sha(git_repo) == base and g.current_branch(git_repo) == "main"
    assert run_git(wt, "log", "-1", "--format=%s") == "Add new.py"


def test_commit_refuses_the_users_checkout_and_wrong_branches(git_repo: Path, tmp_path: Path):
    base = g.head_sha(git_repo)
    wt = tmp_path / "wt"
    g.create_worktree(git_repo, wt, "auto-mate/t1", base)
    (git_repo / "x.txt").write_text("x")
    with pytest.raises(IsolationError, match="user's own checkout"):
        g.commit_all(git_repo, git_repo, "main", "nope")
    with pytest.raises(IsolationError, match="expected task branch"):
        g.commit_all(git_repo, wt, "auto-mate/other", "nope")


def test_remove_worktree_protects_uncommitted_work_unless_forced(git_repo: Path, tmp_path: Path):
    base = g.head_sha(git_repo)
    wt = tmp_path / "wt"
    g.create_worktree(git_repo, wt, "auto-mate/t1", base)
    (wt / "wip.txt").write_text("unreviewed")
    with pytest.raises(IsolationError, match="uncommitted changes"):
        g.remove_worktree(git_repo, wt, "auto-mate/t1", base, force=False)
    assert (wt / "wip.txt").exists()
    assert g.remove_worktree(git_repo, wt, "auto-mate/t1", base, force=True)
    assert not wt.exists() and "auto-mate/t1" not in run_git(git_repo, "branch", "--list")


def test_clean_keeps_a_branch_that_holds_committed_work(git_repo: Path, tmp_path: Path):
    base = g.head_sha(git_repo)
    wt = tmp_path / "wt"
    g.create_worktree(git_repo, wt, "auto-mate/t1", base)
    (wt / "new.py").write_text("x = 1\n")
    sha = g.commit_all(git_repo, wt, "auto-mate/t1", "work")
    assert g.branch_has_commits(git_repo, "auto-mate/t1", base)
    assert not g.remove_worktree(git_repo, wt, "auto-mate/t1", base, force=False)  # worktree gone, branch kept
    assert not wt.exists() and run_git(git_repo, "rev-parse", "auto-mate/t1") == sha


def test_clean_deletes_an_untouched_branch(git_repo: Path, tmp_path: Path):
    base = g.head_sha(git_repo)
    g.create_worktree(git_repo, tmp_path / "wt", "auto-mate/t1", base)
    assert g.remove_worktree(git_repo, tmp_path / "wt", "auto-mate/t1", base, force=False)
    assert "auto-mate/t1" not in run_git(git_repo, "branch", "--list")


def test_committed_config_is_read_from_head_not_the_working_tree(git_repo: Path):
    (git_repo / ".auto-mate.yaml").write_text("verification: {timeout_seconds: 5}\n")
    run_git(git_repo, "add", "-A")
    run_git(git_repo, "commit", "-q", "-m", "cfg")
    (git_repo / ".auto-mate.yaml").write_text("verification: {timeout_seconds: 9999}\n")
    assert "timeout_seconds: 5" in g.read_committed_file(git_repo, "HEAD", ".auto-mate.yaml")
    assert g.read_committed_file(git_repo, "HEAD", "missing.yaml") is None
