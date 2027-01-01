"""Git worktree provisioning for per-terminal isolation (issue #100, Phase 1).

When a supervisor spawns multiple workers via ``handoff``/``assign``, they
share the same git branch and working directory by default -- the exact
"merge conflicts, overwritten files, race conditions" gap issue #100 names.
Passing ``use_worktree=True`` on a spawn gives that one worker an isolated
``git worktree`` checkout on its own branch instead.

Provisioning is this module plus ``use_worktree`` on ``handoff``/``assign``;
leftover worktrees are swept by the ``cao worktrees clean`` CLI command
(dry run by default, ``--yes`` to remove, live terminals always skipped).

No new CAO-side persistence: a worktree's path and branch are both derived
deterministically from the terminal_id CAO already generates for every
terminal (``generate_terminal_id()``, unique and server-controlled, never
user-supplied), so ``create_terminal``/``delete_terminal`` can locate a
worktree at teardown time from the terminal_id alone -- git's own
``.git/worktrees`` bookkeeping is the single source of truth, matching how
this project already treats git as authoritative elsewhere.
"""

import logging
import os
import subprocess

from cli_agent_orchestrator.utils.git import GitFailure, run_git

logger = logging.getLogger(__name__)

# Kept out of the repo's own working tree root and namespaced under one
# directory so a single `git worktree list`/`rm -rf` scopes cleanly to
# everything CAO has ever provisioned here.
WORKTREE_SUBDIR = ".cao/worktrees"
BRANCH_PREFIX = "cao/"

# Local-only git operations (add/remove/list); generous but bounded so a
# hung git process cannot hang terminal creation/deletion indefinitely.
_GIT_TIMEOUT_SECONDS = 30

_WORKTREE_PATH_MARKER = f"{os.sep}{WORKTREE_SUBDIR}{os.sep}"


class WorktreeError(Exception):
    """A git-worktree operation failed (repo resolution, add, or list)."""


def _run_git(args: list[str], cwd: str) -> subprocess.CompletedProcess:
    """Run ``git <args>`` in ``cwd``, never raising -- a nonexistent ``cwd``
    (``OSError``/``FileNotFoundError``) or a hung git process
    (``subprocess.TimeoutExpired``) is reported the SAME way a nonzero exit
    code is: a synthetic failed ``CompletedProcess`` with the exception text
    in ``stderr``. Every caller below already branches on ``returncode != 0``
    for a normal git failure -- routing infra failures through that same
    path (instead of letting them escape as a raw, uncaught exception) is
    what makes ``remove_worktree``'s "never raises" contract, and
    ``find_repo_root``/``create_worktree``/``list_worktrees``'s own
    ``WorktreeError`` contract, both actually hold rather than being
    docstring claims that a missing/unreadable directory quietly breaks.

    The run itself is ``utils/git.run_git``; it inherits this process's environment on purpose."""
    outcome = run_git(args, cwd=cwd, timeout=_GIT_TIMEOUT_SECONDS)
    if not isinstance(outcome, GitFailure):
        return outcome
    if outcome.kind in ("timeout", "unavailable"):
        return subprocess.CompletedProcess(
            args=["git", *args], returncode=1, stdout="", stderr=str(outcome.error)
        )
    # A decode or argument error was never caught here, and still is not.
    raise outcome.error


def find_repo_root(start_path: str) -> str:
    """The git repository root containing ``start_path``.

    ``git worktree add`` must run from inside a real repo's own working
    tree; ``start_path`` may be any subdirectory of it (a supervisor's own
    working directory is not necessarily the repo root).

    Raises:
        WorktreeError: ``start_path`` is not inside a git repository.
    """
    result = _run_git(["rev-parse", "--show-toplevel"], cwd=start_path)
    if result.returncode != 0:
        raise WorktreeError(
            f"{start_path!r} is not inside a git repository -- use_worktree requires "
            f"a real git repo ('git rev-parse --show-toplevel' failed: {result.stderr.strip()})"
        )
    stdout: str = result.stdout
    return stdout.strip()


def worktree_path_for(repo_root: str, terminal_id: str) -> str:
    return os.path.join(repo_root, WORKTREE_SUBDIR, terminal_id)


def _shared_git_dir(checkout: str) -> str:
    """The git directory that every worktree of ``checkout``'s repository shares."""
    result = _run_git(["rev-parse", "--git-common-dir"], cwd=checkout)
    return os.path.realpath(os.path.join(checkout, result.stdout.strip()))


def _main_checkout(repo_root: str) -> str | None:
    """The repository's main checkout, when ``repo_root`` is a worktree of it.

    The path alone is not enough: a separate clone or a submodule can also sit
    below ``.cao/worktrees/``, and its worktrees belong in its own checkout.

    A repository can have no main checkout that git can find: a bare one, or one
    whose git directory is elsewhere (a submodule, ``--separate-git-dir``).
    Return None when a linked worktree has no identifiable main checkout.
    """
    parsed = parse_worktree_path(repo_root)
    while parsed is not None and _shared_git_dir(parsed[0]) == _shared_git_dir(repo_root):
        repo_root = parsed[0]
        parsed = parse_worktree_path(repo_root)

    shared = _shared_git_dir(repo_root)
    own = _run_git(["rev-parse", "--git-dir"], cwd=repo_root)
    if own.returncode != 0:
        return None
    if os.path.realpath(os.path.join(repo_root, own.stdout.strip())) == shared:
        return repo_root
    if os.path.basename(shared) != ".git":
        return None

    main = os.path.dirname(shared)
    toplevel = _run_git(["rev-parse", "--show-toplevel"], cwd=main)
    if toplevel.returncode == 0 and os.path.realpath(toplevel.stdout.strip()) == main:
        worker_dir = os.path.realpath(os.path.join(main, WORKTREE_SUBDIR))
        if os.path.commonpath([worker_dir, repo_root]) != repo_root:
            return main
    return None


def branch_for(terminal_id: str) -> str:
    return f"{BRANCH_PREFIX}{terminal_id}"


def create_worktree(repo_root: str, terminal_id: str) -> str:
    """``git worktree add`` a fresh checkout on its own branch, based on the
    repo's current HEAD. Returns the new worktree's absolute path.

    ``repo_root`` is itself a CAO worktree when a worktree-backed worker
    delegates. The new worktree starts from that worker's HEAD, but goes beside
    its checkout, not inside it: ``git worktree remove --force`` deletes the
    whole directory tree, so ending the first worker would delete the checkout
    and the uncommitted work of the second one while it is still running.

    The same goes for a worktree that the user made: it goes below the main
    checkout. Inside the user's worktree, the ``.gitignore`` that CAO writes would
    hide it from git, and ``git worktree remove`` would delete it even without
    ``--force``.

    ``terminal_id`` is server-generated (never user-supplied), so the
    derived path/branch need no additional sanitization beyond what CAO's
    own terminal-id generator already guarantees (a fixed-alphabet,
    fixed-length id -- see ``generate_terminal_id``).

    Raises:
        WorktreeError: ``git worktree add`` failed (e.g. a stale directory
            or branch from an earlier crashed attempt under the same id --
            unreachable in practice since terminal_id is always fresh, but
            surfaced as a clear error rather than a confusing git failure).
    """
    checkout = _main_checkout(repo_root)
    if checkout is None:
        raise WorktreeError(
            "Cannot place an isolated worker outside the requesting linked worktree. "
            "Run from the repository's main checkout or turn off use_worktree."
        )
    path = worktree_path_for(checkout, terminal_id)
    branch = branch_for(terminal_id)
    result = _run_git(["worktree", "add", "-b", branch, path], cwd=repo_root)
    if result.returncode != 0:
        raise WorktreeError(
            f"'git worktree add' failed for terminal {terminal_id}: {result.stderr.strip()}"
        )
    _ensure_worktree_subdir_gitignored(os.path.dirname(path))
    return path


def _ensure_worktree_subdir_gitignored(worktrees_dir: str) -> None:
    """Best-effort: write ``<worktrees_dir>/.gitignore`` (``*``) the
    first time a worktree is created there, so the main checkout's own
    ``git status``/``git add -A`` never sees -- and never stages as an
    embedded-repo gitlink -- the worktrees CAO provisions inside it. The
    target repo is arbitrary user code; we cannot assume its own
    ``.gitignore`` already excludes ``.cao/worktrees`` (this repo's own
    ``.gitignore`` only excludes its unrelated ``.worktrees``), so CAO must
    write its own ignore file rather than rely on one being present.

    Never raises: a failure here (e.g. read-only filesystem) must not fail
    the worktree creation that already succeeded.
    """
    gitignore_path = os.path.join(worktrees_dir, ".gitignore")
    try:
        if not os.path.exists(gitignore_path):
            with open(gitignore_path, "w", encoding="utf-8") as f:
                f.write("*\n")
    except OSError as e:
        logger.warning("worktree setup: failed to write %s: %s", gitignore_path, e)


def remove_worktree(repo_root: str, terminal_id: str, caller_id: str | None = None) -> None:
    """Best-effort teardown: ``git worktree remove --force`` (agents commonly
    leave modified/untracked files behind, so a plain ``remove`` would
    refuse) followed by a SAFE branch delete (``git branch -d``, not
    ``-D``).

    Deliberately never force-deletes the branch: a worker that committed
    its results to ``cao/<terminal_id>`` before completing (exactly what
    agents are usually instructed to do) must not have that history
    destroyed just because Phase 1 has no merge-back story yet. ``-d``
    only succeeds when the branch has no commits that would be lost (i.e.
    it is unchanged, or already merged); a worker that committed real work
    fails the safe delete and the branch is left behind -- a leak for
    ``cao worktrees clean`` to sweep up later, not silent data
    loss. Only the (uncommitted/untracked) working-tree contents of the
    worktree itself are ever force-discarded.

    ``caller_id`` is the terminal that started this worker. If it has a
    worktree of its own, work that is merged there counts as merged too: that
    is where a worker merges what its own workers did.

    Never raises -- called from terminal-teardown paths (``delete_terminal``,
    and the failure-cleanup path in ``create_terminal``) that must not fail
    the terminal's own deletion/rollback over a worktree cleanup issue.
    Failures are logged, not swallowed silently.
    """
    path = worktree_path_for(repo_root, terminal_id)
    if not os.path.isdir(path):
        # ``repo_root`` may be the worktree this one was requested from (see
        # ``create_worktree``). Older versions did nest it there, so look there first.
        checkout = _main_checkout(repo_root)
        if checkout is not None:
            path = worktree_path_for(checkout, terminal_id)
    branch = branch_for(terminal_id)
    result = _run_git(["worktree", "remove", "--force", path], cwd=repo_root)
    if result.returncode != 0:
        logger.warning(
            "worktree cleanup: 'git worktree remove --force %s' failed: %s",
            path,
            result.stderr.strip(),
        )
    result = _run_git(["branch", "-d", branch], cwd=repo_root)
    if result.returncode != 0 and caller_id:
        caller_checkout = worktree_path_for(repo_root, caller_id)
        # Fails if the caller has no worktree, or has a detached HEAD: then no
        # branch would hold the commits once the caller's worktree is removed.
        if _run_git(["symbolic-ref", "-q", "HEAD"], cwd=caller_checkout).returncode == 0:
            result = _run_git(["branch", "-d", branch], cwd=caller_checkout)
    if result.returncode != 0:
        logger.warning(
            "worktree cleanup: 'git branch -d %s' failed (left in place -- likely has "
            "unmerged commits; merge/push the work, then delete it manually): %s",
            branch,
            result.stderr.strip(),
        )


def list_worktrees(repo_root: str) -> list[dict[str, str | bool]]:
    """Parsed ``git worktree list --porcelain`` for ``repo_root`` -- the AC's
    'list' operation. No CAO-side persistence to query: git's own
    bookkeeping is authoritative, so this always reflects reality even if a
    worktree was added/removed outside CAO.

    Raises:
        WorktreeError: ``repo_root`` is not a git repository, or the list
            command otherwise failed.
    """
    result = _run_git(["worktree", "list", "--porcelain"], cwd=repo_root)
    if result.returncode != 0:
        raise WorktreeError(f"'git worktree list' failed: {result.stderr.strip()}")
    worktrees: list[dict[str, str | bool]] = []
    current: dict[str, str | bool] = {}
    for line in result.stdout.splitlines():
        if not line:
            if current:
                worktrees.append(current)
                current = {}
            continue
        key, _, value = line.partition(" ")
        current[key] = value if value else True
    if current:
        worktrees.append(current)
    return worktrees


def parse_worktree_path(path: object) -> tuple[str, str] | None:
    """If ``path`` looks like a CAO-managed worktree, or a subdirectory of
    one (``<repo_root>/.cao/worktrees/<terminal_id>[/...]``), return
    ``(repo_root, terminal_id)``; otherwise ``None``.

    Used at teardown time to recognize a worktree-provisioned terminal from
    its own live pane working directory alone -- no separate CAO-side
    tracking of "which terminals are worktree-backed" is needed, since the
    path shape itself is the marker.

    Two deliberate choices beyond a naive split:

    - Subdirectories of the worktree are accepted, not just the worktree
      root exactly. tmux reports the pane's CURRENT directory
      (``pane_current_path``): a worker that ``cd``s into a subdirectory
      (very likely) would otherwise no longer be recognized as
      worktree-backed at teardown, leaking the worktree/branch.
    - ``rfind`` (last occurrence), not ``find`` (first), so a nested
      worktree -- ``<repo_root>/.cao/worktrees/A/.cao/worktrees/B``, which
      ``create_worktree`` made before it put B beside A -- resolves to B's
      own ``(repo_root, terminal_id)`` (repo_root = A's worktree root,
      terminal_id = B) instead of failing to parse and leaking B.

    Accepts ``object`` (not just ``str | None``) and returns ``None`` for
    anything that isn't a real string, deliberately: the caller
    (``delete_terminal``) reads this from a backend call whose real contract
    is ``str | None``, but its actual value at any given call site can be
    something else entirely under test doubles/mocks -- this must degrade to
    "not a worktree" rather than raise, since it feeds a real ``git``
    subprocess call two steps downstream.
    """
    if not isinstance(path, str) or not path:
        return None
    idx = path.rfind(_WORKTREE_PATH_MARKER)
    if idx == -1:
        return None
    repo_root = path[:idx]
    remainder = path[idx + len(_WORKTREE_PATH_MARKER) :]
    terminal_id = remainder.split(os.sep, 1)[0]
    if not repo_root or not terminal_id:
        return None
    return repo_root, terminal_id
