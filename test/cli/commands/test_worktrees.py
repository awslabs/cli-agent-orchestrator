"""Tests for `cao worktrees clean` (issue #1741)."""

from __future__ import annotations

import subprocess
from pathlib import Path

from click.testing import CliRunner

from cli_agent_orchestrator.cli.main import cli
from cli_agent_orchestrator.services.worktree_service import create_worktree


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
