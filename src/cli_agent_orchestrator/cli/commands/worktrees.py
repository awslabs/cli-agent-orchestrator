"""Sweep leftover CAO-managed git worktrees (issue #1741)."""

from __future__ import annotations

import os

import click

from cli_agent_orchestrator.services.worktree_service import (
    WorktreeError,
    _run_git,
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
    result = _run_git(["branch", "--list", branch], cwd=repo_root)
    return result.returncode == 0 and bool(result.stdout.strip())


def _live_terminal_ids() -> set[str] | None:
    """Terminal IDs with a live record, or None if the DB cannot be read.

    A worktree whose terminal still exists is a running worker's checkout,
    never a leftover: force-removing it would discard uncommitted files.
    """
    try:
        from cli_agent_orchestrator.clients.database import list_all_terminals

        return {str(row["id"]) for row in list_all_terminals() if row.get("id")}
    except Exception:
        return None


@worktrees.command("clean")
@click.option(
    "--yes",
    is_flag=True,
    help="Remove the listed CAO worktrees. Without this, only list them (dry run).",
)
def clean(yes: bool) -> None:
    """List leftover CAO worktrees, or remove them with --yes.

    Only worktrees under .cao/worktrees/ are ever touched, and never one
    whose terminal is still live. Branches are only safe-deleted
    (git branch -d); a branch with unmerged commits is kept and
    reported, never force-deleted.
    """
    try:
        repo_root = find_repo_root(os.getcwd())
        entries = list_worktrees(repo_root)
    except WorktreeError as exc:
        raise click.UsageError(str(exc)) from exc

    # (path, terminal_id, branch_name, entry_root)
    parsed_entries: list[tuple[str, str, str, str]] = []
    for entry in entries:
        path = entry.get("worktree")
        parsed = parse_worktree_path(path)
        if parsed is None or not isinstance(path, str):
            continue
        entry_root, terminal_id = parsed
        branch = entry.get("branch")
        branch_name = (
            branch.removeprefix("refs/heads/")
            if isinstance(branch, str)
            else branch_for(terminal_id)
        )
        parsed_entries.append((path, terminal_id, branch_name, entry_root))

    # This repo's own CAO worktrees, plus CAO worktrees nested inside one
    # of them (a worktree-backed supervisor's workers). Nested ones must
    # be removed before their parent, or the parent's force-remove would
    # delete their directories while leaving their admin entries behind.
    # Worktrees belonging to some other repo are never touched.
    root_paths = [
        path
        for path, _tid, _branch, entry_root in parsed_entries
        if os.path.realpath(entry_root) == os.path.realpath(repo_root)
    ]

    def _is_nested(path: str) -> bool:
        real = os.path.realpath(path)
        return any(real.startswith(os.path.realpath(root) + os.sep) for root in root_paths)

    cao_entries = [
        entry
        for entry in parsed_entries
        if os.path.realpath(entry[3]) == os.path.realpath(repo_root) or _is_nested(entry[0])
    ]
    # Deepest first so nested worktrees go before their parent.
    cao_entries.sort(key=lambda entry: entry[0].count(os.sep), reverse=True)

    if not cao_entries:
        click.echo("No CAO-managed worktrees found.")
        return

    live_ids = _live_terminal_ids()
    if live_ids is None and yes:
        raise click.ClickException(
            "Could not read the terminal database, so live worktrees cannot "
            "be ruled out. Refusing to remove anything."
        )

    def _is_live(entry: tuple[str, str, str, str]) -> bool:
        if live_ids is None:
            return False
        if entry[1] in live_ids:
            return True
        # A parent containing a live nested worktree is also in use.
        real = os.path.realpath(entry[0])
        return any(
            other[1] in live_ids and os.path.realpath(other[0]).startswith(real + os.sep)
            for other in cao_entries
        )

    orphans = [entry for entry in cao_entries if not _is_live(entry)]
    live = [entry for entry in cao_entries if _is_live(entry)]

    if not yes:
        if live_ids is None:
            click.echo(
                "Warning: could not read the terminal database; "
                "live worktrees cannot be ruled out.",
                err=True,
            )
        if orphans:
            click.echo(
                "CAO-managed worktrees that would be removed " "(dry run, use --yes to remove):"
            )
            for path, _terminal_id, branch_name, _root in orphans:
                click.echo(f"  {path}  (branch {branch_name})")
        else:
            click.echo("No leftover CAO-managed worktrees found.")
        for path, terminal_id, _branch, _root in live:
            click.echo(f"  {path}  (in use by live terminal {terminal_id}; skipped)")
        return

    failures = 0
    for path, terminal_id, _branch_name, entry_root in orphans:
        remove_worktree(entry_root, terminal_id)
        if os.path.exists(path):
            failures += 1
            click.echo(f"Failed to remove worktree {path}; left in place.", err=True)
            continue
        click.echo(f"Removed worktree {path}.")
        # remove_worktree safe-deletes cao/<terminal_id>, whatever branch
        # the worker had checked out; report on that branch.
        cao_branch = branch_for(terminal_id)
        if _branch_exists(entry_root, cao_branch):
            click.echo(
                f"Kept branch {cao_branch}: it has unmerged commits and was not "
                "force-deleted. Merge or push the work, then delete it manually."
            )
    for path, terminal_id, _branch, _root in live:
        click.echo(f"Skipped worktree {path}: terminal {terminal_id} is still live.")
    if failures:
        raise click.ClickException(
            f"{failures} worktree(s) could not be removed and were left in place."
        )
