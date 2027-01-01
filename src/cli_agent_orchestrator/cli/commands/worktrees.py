"""Sweep leftover CAO-managed git worktrees (issue #1741)."""

from __future__ import annotations

import os
import time

import click

from cli_agent_orchestrator.services.worktree_service import (
    WorktreeError,
    _run_git,
    branch_for,
    find_repo_root,
    list_worktrees,
    parse_worktree_path,
    remove_worktree,
    worktree_path_for,
)

# A terminal's worktree is created before its database row is written
# (tmux setup happens in between), so a just-created worktree with no
# live record may belong to a still-starting terminal, not a leftover.
_GRACE_SECONDS = 120


@click.group()
def worktrees() -> None:
    """List and remove leftover CAO-managed git worktrees."""


def _branch_exists(repo_root: str, branch: str) -> bool:
    result = _run_git(["branch", "--list", branch], cwd=repo_root)
    return result.returncode == 0 and bool(result.stdout.strip())


def _live_terminals() -> tuple[set[str], list[tuple[str, str]]] | None:
    """Live terminal IDs and working directories, or None if unreadable.

    A worktree whose terminal still exists is a running worker's checkout,
    never a leftover: force-removing it would discard uncommitted files.
    The path ID is not the only user, though: another live terminal can
    run with its working directory inside this worktree, so those
    directories are returned too (realpath-normalised).
    """
    try:
        from cli_agent_orchestrator.clients.database import list_all_terminals

        rows = list_all_terminals()
    except Exception:
        return None
    ids = {str(row["id"]) for row in rows if row.get("id")}
    cwds = [
        (str(row["id"]), os.path.realpath(str(row["working_directory"])))
        for row in rows
        if row.get("id") and row.get("working_directory")
    ]
    return ids, cwds


@worktrees.command("clean")
@click.option(
    "--yes",
    is_flag=True,
    help=(
        "Remove the listed CAO worktrees, discarding any uncommitted or "
        "untracked files in them. Worktrees of live terminals are skipped. "
        "Without this, only list them (dry run)."
    ),
)
def clean(yes: bool) -> None:
    """List leftover CAO worktrees, or remove them with --yes.

    Only worktrees under .cao/worktrees/ are ever touched, and never one
    whose terminal is still live. Removal force-discards uncommitted and
    untracked files in the worktree. Branches are only safe-deleted
    (git branch -d); a branch with unmerged commits is kept and
    reported, never force-deleted. A detached-HEAD worktree whose HEAD
    commit is on no branch is skipped, so its commits are not lost.
    A worktree created in the last two minutes is also skipped: it may
    belong to a terminal that is still starting up.
    """
    try:
        repo_root = find_repo_root(os.getcwd())
    except WorktreeError as exc:
        # find_repo_root's message names use_worktree, a spawn option this
        # command does not have; say what to do instead.
        raise click.UsageError(
            "Run `cao worktrees clean` inside the git repository whose "
            "CAO worktrees you want to clean."
        ) from exc
    try:
        entries = list_worktrees(repo_root)
    except WorktreeError as exc:
        raise click.UsageError(str(exc)) from exc

    # (path, terminal_id, branch_label, entry_root, detached_head_sha)
    # branch_label is None for a detached HEAD; detached_head_sha is its
    # HEAD commit, or None when a branch is checked out.
    parsed_entries: list[tuple[str, str, str | None, str, str | None]] = []
    for entry in entries:
        path = entry.get("worktree")
        parsed = parse_worktree_path(path)
        if parsed is None or not isinstance(path, str):
            continue
        entry_root, terminal_id = parsed
        # parse_worktree_path also accepts subdirectories of a worktree
        # (teardown recognises a pane that cd'd inside one). Here that
        # would be a bypass: a worktree registered at
        # .cao/worktrees/A/x parses as terminal A, but the skip checks
        # would run against x (its age, its branch) while removal
        # force-deletes parent A itself -- defeating A's own live /
        # detached / still-starting protection. Only sweep entries that
        # are exactly a CAO worktree root.
        if os.path.realpath(path) != os.path.realpath(worktree_path_for(entry_root, terminal_id)):
            continue
        branch = entry.get("branch")
        if isinstance(branch, str):
            branch_name: str | None = branch.removeprefix("refs/heads/")
            detached_sha: str | None = None
        else:
            # Detached HEAD: labelling it cao/<terminal_id> would claim a
            # branch that is not checked out, and removing it could
            # discard commits that exist on no branch at all.
            branch_name = None
            head = entry.get("HEAD")
            detached_sha = head if isinstance(head, str) and head else ""
        parsed_entries.append((path, terminal_id, branch_name, entry_root, detached_sha))

    # This repo's own CAO worktrees, plus CAO worktrees nested inside one
    # of them (a worktree-backed supervisor's workers). Nested ones must
    # be removed before their parent, or the parent's force-remove would
    # delete their directories while leaving their admin entries behind.
    # Worktrees belonging to some other repo are never touched.
    root_paths = [
        path
        for path, _tid, _branch, entry_root, _sha in parsed_entries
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

    live = _live_terminals()
    live_ids = live[0] if live is not None else None
    live_cwds = live[1] if live is not None else []
    if live_ids is None and yes:
        raise click.ClickException(
            "Could not read the terminal database, so live worktrees cannot "
            "be ruled out. Refusing to remove anything."
        )

    def _detached_uncontained(entry: tuple[str, str, str | None, str, str | None]) -> bool:
        """Detached HEAD whose commit is on no branch: removing the
        worktree would discard those commits, so it is never swept."""
        sha = entry[4]
        if sha is None:
            return False
        if not sha:
            return True
        result = _run_git(["branch", "--contains", sha], cwd=entry[3])
        return result.returncode != 0 or not result.stdout.strip()

    def _is_young(path: str) -> bool:
        # The .git file is written when the worktree is created and is not
        # touched by later activity inside the checkout, unlike the
        # directory's own mtime.
        try:
            mtime = os.stat(os.path.join(path, ".git")).st_mtime
        except OSError:
            try:
                mtime = os.stat(path).st_mtime
            except OSError:
                return False
        return time.time() - mtime < _GRACE_SECONDS

    def _live_cwd_user(path: str) -> str | None:
        """Live terminal whose working directory is this worktree or
        inside it, if any: removing the worktree would pull the
        checkout from under that running worker."""
        real = os.path.realpath(path)
        for terminal_id, cwd in live_cwds:
            if cwd == real or cwd.startswith(real + os.sep):
                return terminal_id
        return None

    def _skip_reason(entry: tuple[str, str, str | None, str, str | None]) -> str | None:
        if live_ids is not None and entry[1] in live_ids:
            return f"in use by live terminal {entry[1]}"
        cwd_user = _live_cwd_user(entry[0])
        if cwd_user is not None:
            return f"in use by live terminal {cwd_user} working inside it"
        if _detached_uncontained(entry):
            return "detached HEAD with commits on no branch"
        if _is_young(entry[0]):
            return "created less than 2 minutes ago; may belong to a still-starting terminal"
        # A parent containing a protected nested worktree is also kept:
        # force-removing it would delete the nested checkout with it.
        real = os.path.realpath(entry[0])
        for other in cao_entries:
            if other is entry:
                continue
            if not os.path.realpath(other[0]).startswith(real + os.sep):
                continue
            if live_ids is not None and other[1] in live_ids:
                return f"contains live nested worktree of terminal {other[1]}"
            nested_cwd_user = _live_cwd_user(other[0])
            if nested_cwd_user is not None:
                return (
                    "contains a nested worktree in use by live terminal "
                    f"{nested_cwd_user} working inside it"
                )
            if _detached_uncontained(other):
                return "contains a detached-HEAD nested worktree with commits on no branch"
            if _is_young(other[0]):
                return "contains a nested worktree created less than 2 minutes ago"
        # Any other registered worktree nested inside this one is not
        # swept before its parent (it is not a CAO root: a user's own
        # worktree at .cao/worktrees/A/x, say), so force-removing the
        # parent would delete that checkout too. Non-CAO worktrees are
        # never touched, so the parent is kept.
        cao_paths = {os.path.realpath(other[0]) for other in cao_entries}
        for registered in entries:
            other_path = registered.get("worktree")
            if not isinstance(other_path, str):
                continue
            other_real = os.path.realpath(other_path)
            if other_real.startswith(real + os.sep) and other_real not in cao_paths:
                return "contains a non-CAO nested worktree that is never swept"
        return None

    # Compute each reason once: _skip_reason reads the clock (grace
    # period), so a second call could disagree and drop an entry from
    # both lists.
    reasons = [(entry, _skip_reason(entry)) for entry in cao_entries]
    orphans = [entry for entry, reason in reasons if reason is None]
    skipped = [(entry, reason) for entry, reason in reasons if reason is not None]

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
            for path, _terminal_id, branch_name, _root, _sha in orphans:
                label = f"branch {branch_name}" if branch_name else "detached HEAD"
                click.echo(f"  {path}  ({label})")
        else:
            click.echo("No leftover CAO-managed worktrees found.")
        for (path, _terminal_id, _branch, _root, _sha), reason in skipped:
            click.echo(f"  {path}  ({reason}; skipped)")
        return

    failures = 0
    failed_paths: list[str] = []
    for path, terminal_id, _branch_name, entry_root, _sha in orphans:
        # Deepest-first ordering means a nested worktree that failed to
        # remove (e.g. locked) is already known here. Force-removing its
        # parent would recursively delete that nested checkout anyway --
        # the exact files the failure just preserved -- so keep parents
        # of failed worktrees too.
        real = os.path.realpath(path)
        blocking = [
            failed for failed in failed_paths if os.path.realpath(failed).startswith(real + os.sep)
        ]
        if blocking:
            failures += 1
            failed_paths.append(path)
            click.echo(
                f"Failed to remove worktree {path}; left in place because "
                f"nested worktree {blocking[0]} could not be removed.",
                err=True,
            )
            continue
        remove_worktree(entry_root, terminal_id)
        if os.path.exists(path):
            failures += 1
            failed_paths.append(path)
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
    for (path, _terminal_id, _branch, _root, _sha), reason in skipped:
        click.echo(f"Skipped worktree {path}: {reason}.")
    if failures:
        raise click.ClickException(
            f"{failures} worktree(s) could not be removed and were left in place."
        )
