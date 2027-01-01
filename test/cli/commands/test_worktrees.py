"""Tests for `cao worktrees clean` (issue #1741)."""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

from click.testing import CliRunner

from cli_agent_orchestrator.cli.main import cli
from cli_agent_orchestrator.services.worktree_service import create_worktree as _create_worktree


def create_worktree(repo_root: str, terminal_id: str) -> str:
    """Create a worktree old enough to sweep: backdate its .git file past
    the still-starting grace period, as a real leftover would be."""
    path = _create_worktree(repo_root, terminal_id)
    old = time.time() - 3600
    os.utime(Path(path) / ".git", (old, old))
    return path


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True)
    return result.stdout


def _make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "user@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "README.md").write_text("hi\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "init")
    return repo


def create_nested_worktree(repo: Path, parent: str, terminal_id: str, *, old: bool = True) -> str:
    """A legacy nested CAO worktree inside ``parent``.

    Current create_worktree puts a delegated worker's checkout beside its
    parent, but older versions nested it at
    ``<parent>/.cao/worktrees/<terminal_id>``; the sweep must still
    handle those leftovers, so build one the way git would have.
    """
    path = Path(parent) / ".cao" / "worktrees" / terminal_id
    path.parent.mkdir(parents=True, exist_ok=True)
    _git(repo, "worktree", "add", "-b", f"cao/{terminal_id}", str(path))
    if old:
        stamp = time.time() - 3600
        os.utime(path / ".git", (stamp, stamp))
    return str(path)


def test_dry_run_lists_and_removes_nothing(tmp_path, monkeypatch):
    repo = _make_repo(tmp_path)
    path = create_worktree(str(repo), "term1")
    monkeypatch.chdir(repo)

    result = CliRunner().invoke(cli, ["worktrees", "clean"])

    assert result.exit_code == 0, result.output
    assert "dry run" in result.output
    assert path in result.output
    assert Path(path).exists()


def test_yes_removes_cao_worktree(tmp_path, monkeypatch):
    repo = _make_repo(tmp_path)
    path = create_worktree(str(repo), "term1")
    monkeypatch.chdir(repo)

    result = CliRunner().invoke(cli, ["worktrees", "clean", "--yes"])

    assert result.exit_code == 0, result.output
    assert "Removed worktree" in result.output
    assert not Path(path).exists()
    assert "cao/term1" not in _git(repo, "branch", "--list", "cao/term1")


def test_non_cao_worktree_never_touched(tmp_path, monkeypatch):
    repo = _make_repo(tmp_path)
    other = tmp_path / "other-wt"
    _git(repo, "worktree", "add", "-b", "other-branch", str(other))
    monkeypatch.chdir(repo)

    result = CliRunner().invoke(cli, ["worktrees", "clean", "--yes"])

    assert result.exit_code == 0, result.output
    assert "No CAO-managed worktrees found." in result.output
    assert other.exists()


def test_unmerged_branch_kept_and_reported(tmp_path, monkeypatch):
    repo = _make_repo(tmp_path)
    path = create_worktree(str(repo), "term1")
    wt = Path(path)
    (wt / "work.txt").write_text("work\n", encoding="utf-8")
    _git(wt, "add", ".")
    _git(wt, "commit", "-qm", "worker work")
    monkeypatch.chdir(repo)

    result = CliRunner().invoke(cli, ["worktrees", "clean", "--yes"])

    assert result.exit_code == 0, result.output
    assert not wt.exists()
    assert "Kept branch cao/term1" in result.output
    assert "cao/term1" in _git(repo, "branch", "--list", "cao/term1")


def test_live_terminal_worktree_skipped(tmp_path, monkeypatch):
    repo = _make_repo(tmp_path)
    live_path = create_worktree(str(repo), "term-live")
    orphan_path = create_worktree(str(repo), "term-orphan")
    monkeypatch.chdir(repo)
    monkeypatch.setattr(
        "cli_agent_orchestrator.clients.database.list_all_terminals",
        lambda: [{"id": "term-live"}],
    )

    dry = CliRunner().invoke(cli, ["worktrees", "clean"])
    assert dry.exit_code == 0, dry.output
    assert "in use by live terminal term-live" in dry.output

    result = CliRunner().invoke(cli, ["worktrees", "clean", "--yes"])

    assert result.exit_code == 0, result.output
    assert Path(live_path).exists()
    assert not Path(orphan_path).exists()
    assert "in use by live terminal term-live" in result.output


def test_failed_removal_exits_nonzero(tmp_path, monkeypatch):
    repo = _make_repo(tmp_path)
    path = create_worktree(str(repo), "term1")
    _git(repo, "worktree", "lock", path)
    monkeypatch.chdir(repo)

    result = CliRunner().invoke(cli, ["worktrees", "clean", "--yes"])

    assert result.exit_code != 0, result.output
    assert "Failed to remove" in result.output
    assert Path(path).exists()


def test_nested_worktree_removed_before_parent(tmp_path, monkeypatch):
    repo = _make_repo(tmp_path)
    parent = create_worktree(str(repo), "term-parent")
    nested = create_nested_worktree(repo, parent, "term-nested")
    monkeypatch.chdir(repo)

    result = CliRunner().invoke(cli, ["worktrees", "clean", "--yes"])

    assert result.exit_code == 0, result.output
    assert not Path(nested).exists()
    assert not Path(parent).exists()
    assert "cao/term-nested" not in _git(repo, "branch", "--list", "cao/term-nested")


def test_detached_head_labelled_detached_not_cao_branch(tmp_path, monkeypatch):
    repo = _make_repo(tmp_path)
    path = create_worktree(str(repo), "term1")
    _git(Path(path), "checkout", "-q", "--detach")
    monkeypatch.chdir(repo)

    result = CliRunner().invoke(cli, ["worktrees", "clean"])

    assert result.exit_code == 0, result.output
    assert "(detached HEAD)" in result.output
    assert "(branch cao/term1)" not in result.output


def test_detached_head_uncontained_commits_skipped(tmp_path, monkeypatch):
    repo = _make_repo(tmp_path)
    path = create_worktree(str(repo), "term1")
    wt = Path(path)
    _git(wt, "checkout", "-q", "--detach")
    (wt / "work.txt").write_text("work\n", encoding="utf-8")
    _git(wt, "add", ".")
    _git(wt, "commit", "-qm", "detached work")
    monkeypatch.chdir(repo)

    dry = CliRunner().invoke(cli, ["worktrees", "clean"])
    assert dry.exit_code == 0, dry.output
    assert "detached HEAD with commits on no branch" in dry.output

    result = CliRunner().invoke(cli, ["worktrees", "clean", "--yes"])

    assert result.exit_code == 0, result.output
    assert wt.exists()
    assert "Skipped worktree" in result.output


def test_unreadable_terminal_db_refuses_yes(tmp_path, monkeypatch):
    repo = _make_repo(tmp_path)
    path = create_worktree(str(repo), "term1")
    monkeypatch.chdir(repo)

    def _boom():
        raise RuntimeError("database unavailable")

    monkeypatch.setattr("cli_agent_orchestrator.clients.database.list_all_terminals", _boom)

    dry = CliRunner().invoke(cli, ["worktrees", "clean"])
    assert dry.exit_code == 0, dry.output
    assert "Warning: could not read the terminal database" in dry.output
    assert "live worktrees cannot be ruled out" in dry.output
    assert Path(path).exists()

    result = CliRunner().invoke(cli, ["worktrees", "clean", "--yes"])

    assert result.exit_code != 0, result.output
    assert "Refusing to remove anything" in result.output
    assert Path(path).exists()


def test_live_nested_worktree_keeps_parent(tmp_path, monkeypatch):
    repo = _make_repo(tmp_path)
    parent = create_worktree(str(repo), "term-parent")
    nested = create_nested_worktree(repo, parent, "term-nested")
    orphan = create_worktree(str(repo), "term-orphan")
    monkeypatch.chdir(repo)
    monkeypatch.setattr(
        "cli_agent_orchestrator.clients.database.list_all_terminals",
        lambda: [{"id": "term-nested"}],
    )

    result = CliRunner().invoke(cli, ["worktrees", "clean", "--yes"])

    assert result.exit_code == 0, result.output
    assert Path(parent).exists()
    assert Path(nested).exists()
    assert not Path(orphan).exists()
    assert "contains live nested worktree" in result.output


def test_switched_branch_not_reported_as_kept(tmp_path, monkeypatch):
    repo = _make_repo(tmp_path)
    path = create_worktree(str(repo), "term1")
    _git(Path(path), "checkout", "-qb", "other-branch")
    monkeypatch.chdir(repo)

    result = CliRunner().invoke(cli, ["worktrees", "clean", "--yes"])

    assert result.exit_code == 0, result.output
    assert not Path(path).exists()
    assert "Kept branch" not in result.output


def test_locked_nested_worktree_keeps_parent(tmp_path, monkeypatch):
    repo = _make_repo(tmp_path)
    parent = create_worktree(str(repo), "term-parent")
    nested = create_nested_worktree(repo, parent, "term-nested")
    _git(Path(parent), "worktree", "lock", nested)
    monkeypatch.chdir(repo)

    result = CliRunner().invoke(cli, ["worktrees", "clean", "--yes"])

    assert result.exit_code != 0, result.output
    assert Path(nested).exists()
    assert Path(parent).exists()
    assert "could not be removed" in result.output


def test_not_a_repo_error_is_command_specific(tmp_path, monkeypatch):
    plain = tmp_path / "plain"
    plain.mkdir()
    monkeypatch.chdir(plain)

    result = CliRunner().invoke(cli, ["worktrees", "clean"])

    assert result.exit_code != 0, result.output
    assert "inside the git repository" in result.output
    assert "use_worktree" not in result.output


def test_young_worktree_skipped_as_still_starting(tmp_path, monkeypatch):
    repo = _make_repo(tmp_path)
    young = _create_worktree(str(repo), "term-young")
    orphan = create_worktree(str(repo), "term-orphan")
    monkeypatch.chdir(repo)

    dry = CliRunner().invoke(cli, ["worktrees", "clean"])
    assert dry.exit_code == 0, dry.output
    assert "still-starting terminal" in dry.output

    result = CliRunner().invoke(cli, ["worktrees", "clean", "--yes"])

    assert result.exit_code == 0, result.output
    assert Path(young).exists()
    assert not Path(orphan).exists()


def test_live_terminal_working_inside_worktree_skipped(tmp_path, monkeypatch):
    repo = _make_repo(tmp_path)
    leaked = create_worktree(str(repo), "term-gone")
    orphan = create_worktree(str(repo), "term-orphan")
    monkeypatch.chdir(repo)
    # Terminal B is live with its working directory inside A's leaked
    # worktree; A's own record is gone.
    monkeypatch.setattr(
        "cli_agent_orchestrator.clients.database.list_all_terminals",
        lambda: [{"id": "term-b", "working_directory": str(Path(leaked) / "src")}],
    )

    dry = CliRunner().invoke(cli, ["worktrees", "clean"])
    assert dry.exit_code == 0, dry.output
    assert "in use by live terminal term-b working inside it" in dry.output

    result = CliRunner().invoke(cli, ["worktrees", "clean", "--yes"])

    assert result.exit_code == 0, result.output
    assert Path(leaked).exists()
    assert not Path(orphan).exists()


def test_detached_nested_worktree_keeps_parent(tmp_path, monkeypatch):
    repo = _make_repo(tmp_path)
    parent = create_worktree(str(repo), "term-parent")
    nested = create_nested_worktree(repo, parent, "term-nested")
    wt = Path(nested)
    _git(wt, "checkout", "-q", "--detach")
    (wt / "work.txt").write_text("work\n", encoding="utf-8")
    _git(wt, "add", ".")
    _git(wt, "commit", "-qm", "detached work")
    monkeypatch.chdir(repo)

    result = CliRunner().invoke(cli, ["worktrees", "clean", "--yes"])

    assert result.exit_code == 0, result.output
    assert Path(parent).exists()
    assert wt.exists()
    assert "contains a detached-HEAD nested worktree" in result.output


def test_young_nested_worktree_keeps_parent(tmp_path, monkeypatch):
    repo = _make_repo(tmp_path)
    parent = create_worktree(str(repo), "term-parent")
    nested = create_nested_worktree(repo, parent, "term-nested", old=False)
    monkeypatch.chdir(repo)

    result = CliRunner().invoke(cli, ["worktrees", "clean", "--yes"])

    assert result.exit_code == 0, result.output
    assert Path(parent).exists()
    assert Path(nested).exists()
    assert "contains a nested worktree created less than 2 minutes ago" in result.output


def test_subdirectory_worktree_does_not_bypass_parent_skip(tmp_path, monkeypatch):
    # A worktree registered inside a CAO worktree (.cao/worktrees/A/x)
    # parses as terminal A. It must not let the sweep remove parent A
    # when A itself is protected (here: detached HEAD, uncontained).
    repo = _make_repo(tmp_path)
    parent = create_worktree(str(repo), "term-parent")
    wt = Path(parent)
    _git(wt, "checkout", "-q", "--detach")
    (wt / "work.txt").write_text("work\n", encoding="utf-8")
    _git(wt, "add", ".")
    _git(wt, "commit", "-qm", "detached work")
    sub = wt / "x"
    _git(repo, "worktree", "add", "-b", "sub-branch", str(sub))
    old = time.time() - 3600
    os.utime(sub / ".git", (old, old))
    monkeypatch.chdir(repo)

    result = CliRunner().invoke(cli, ["worktrees", "clean", "--yes"])

    assert result.exit_code == 0, result.output
    assert wt.exists()
    assert sub.exists()
    assert "detached HEAD with commits on no branch" in result.output
    assert "Removed worktree" not in result.output


def test_non_cao_nested_worktree_keeps_parent(tmp_path, monkeypatch):
    # A user's own worktree registered inside an unprotected CAO
    # worktree (.cao/worktrees/A/x) is never swept itself, so removing
    # parent A would force-delete x with it. The parent must be kept.
    repo = _make_repo(tmp_path)
    parent = create_worktree(str(repo), "term-parent")
    sub = Path(parent) / "x"
    _git(repo, "worktree", "add", "-b", "sub-branch", str(sub))
    (sub / "work.txt").write_text("work\n", encoding="utf-8")
    old = time.time() - 3600
    os.utime(sub / ".git", (old, old))
    monkeypatch.chdir(repo)

    dry = CliRunner().invoke(cli, ["worktrees", "clean"])
    assert dry.exit_code == 0, dry.output
    assert "contains a non-CAO nested worktree" in dry.output

    result = CliRunner().invoke(cli, ["worktrees", "clean", "--yes"])

    assert result.exit_code == 0, result.output
    assert Path(parent).exists()
    assert sub.exists()
    assert (sub / "work.txt").exists()
    assert "Removed worktree" not in result.output


def test_clean_from_linked_worktree_leaves_workers_under_main(tmp_path, monkeypatch):
    repo = _make_repo(tmp_path)
    linked = tmp_path / "feature"
    _git(repo, "worktree", "add", "-q", "-b", "feature", str(linked))
    path = create_worktree(str(linked), "term1")
    old = time.time() - 3600
    os.utime(Path(path) / ".git", (old, old))
    monkeypatch.chdir(linked)

    result = CliRunner().invoke(cli, ["worktrees", "clean", "--yes"])

    assert result.exit_code == 0, result.output
    assert "No CAO-managed worktrees found." in result.output
    assert Path(path).exists()

    monkeypatch.chdir(repo)
    result = CliRunner().invoke(cli, ["worktrees", "clean", "--yes"])

    assert result.exit_code == 0, result.output
    assert not Path(path).exists()
    assert linked.exists()


def test_legacy_worker_inside_linked_worktree_cleaned_from_there(tmp_path, monkeypatch):
    repo = _make_repo(tmp_path)
    linked = tmp_path / "feature"
    _git(repo, "worktree", "add", "-q", "-b", "feature", str(linked))
    path = create_nested_worktree(repo, str(linked), "term1")
    monkeypatch.chdir(linked)

    result = CliRunner().invoke(cli, ["worktrees", "clean", "--yes"])

    assert result.exit_code == 0, result.output
    assert not Path(path).exists()
    assert linked.exists()


def test_inside_cao_worktree_does_not_sweep_the_ones_beside_it(tmp_path, monkeypatch):
    repo = _make_repo(tmp_path)
    own = create_worktree(str(repo), "term1")
    beside = create_worktree(str(repo), "term2")
    nested = create_nested_worktree(repo, own, "term3")
    monkeypatch.chdir(own)

    result = CliRunner().invoke(cli, ["worktrees", "clean", "--yes"])

    assert result.exit_code == 0, result.output
    assert not Path(nested).exists()
    assert Path(own).exists()
    assert Path(beside).exists()
