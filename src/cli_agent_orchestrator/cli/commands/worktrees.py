"""Sweep leftover CAO-managed git worktrees (issue #1741)."""

from __future__ import annotations

import os
import subprocess

import click

from cli_agent_orchestrator.services.worktree_service import (
    WorktreeError,
    branch_for,
    find_repo_root,
    list_worktrees,
    parse_worktree_path,
    remove_worktree,
)


@click.group()
def worktrees() -> None:
    """List and remove leftover CAO-managed git worktrees."""


def _branch_exists(repo_root: str, branch: str) -> bool:
    result = subprocess.run(
        ["git", "branch", "--list", branch],
        cwd=repo_root,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return result.returncode == 0 and bool(result.stdout.strip())


@worktrees.command("clean")
@click.option(
    "--yes",
    is_flag=True,
    help="Remove the listed CAO worktrees. Without this, only list them (dry run).",
)
def clean(yes: bool) -> None:
    """List leftover CAO worktrees, or remove them with --yes.

    Only worktrees under .cao/worktrees/ are ever touched. Branches are
    only safe-deleted (git branch -d); a branch with unmerged commits is
    kept and reported, never force-deleted.
    """
    try:
        repo_root = find_repo_root(os.getcwd())
        entries = list_worktrees(repo_root)
    except WorktreeError as exc:
        raise click.UsageError(str(exc)) from exc

    cao_entries: list[tuple[str, str, str]] = []
    for entry in entries:
        path = entry.get("worktree")
        parsed = parse_worktree_path(path)
        if parsed is None or not isinstance(path, str):
            continue
        entry_root, terminal_id = parsed
        # Only this repo's own CAO worktrees, not a nested repo's.
        if os.path.realpath(entry_root) != os.path.realpath(repo_root):
            continue
        branch = entry.get("branch")
        branch_name = (
            branch.removeprefix("refs/heads/")
            if isinstance(branch, str)
            else branch_for(terminal_id)
        )
        cao_entries.append((path, terminal_id, branch_name))

    if not cao_entries:
        click.echo("No CAO-managed worktrees found.")
        return

    if not yes:
        click.echo("CAO-managed worktrees that would be removed (dry run, use --yes to remove):")
        for path, _terminal_id, branch_name in cao_entries:
            click.echo(f"  {path}  (branch {branch_name})")
        return

    for path, terminal_id, branch_name in cao_entries:
        remove_worktree(repo_root, terminal_id)
        if os.path.exists(path):
            click.echo(f"Failed to remove worktree {path}; left in place.", err=True)
            continue
        click.echo(f"Removed worktree {path}.")
        if _branch_exists(repo_root, branch_name):
            click.echo(
                f"Kept branch {branch_name}: it has unmerged commits and was not "
                "force-deleted. Merge or push the work, then delete it manually."
            )
