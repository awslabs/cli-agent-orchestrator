"""Read ``git_contains@1`` facts from a local repository: no network, no repository code.

Only four plumbing reads run, each as an argv list with no shell, a timeout and a scrubbed
environment. Every failure reads ``None`` (unknown), never satisfied and never false.

Facts are ``{"ref_head": <sha>, "contains": bool}``, ``{"commit_present": False}`` or ``None``.
Each ``None`` notes a fixed reason code, never the path, ref or SHA, for a caller that reads inside
:func:`collect_unknown_reasons`.
"""

import os
import re
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Iterator

from cli_agent_orchestrator.utils.git import GitFailure, run_git, scrubbed_git_environment

GIT_TIMEOUT_SECONDS: float = 5
# The git time one refresh may spend in total, across every leaf. It equals how long a second
# refresh waits for the workplace lock (backlog.refresh.REFRESH_WAIT_SECONDS), so a single slow
# repository can no longer make every waiter fail. Leaves left when it runs out read unknown.
GIT_REFRESH_BUDGET_SECONDS: float = 5.0
_SHA = re.compile(r"[0-9a-f]{40}")


@dataclass
class GitBudget:
    """The git time still left to spend. Only the time inside git calls is taken from it."""

    remaining: float


_unknown_reasons: ContextVar[set[str] | None] = ContextVar("git_unknown_reasons", default=None)


@contextmanager
def collect_unknown_reasons() -> Iterator[set[str]]:
    """Gather the reason codes of the unknown git reads made inside the block."""
    reasons: set[str] = set()
    token = _unknown_reasons.set(reasons)
    try:
        yield reasons
    finally:
        _unknown_reasons.reset(token)


def note_unknown(reason: str) -> None:
    """Record why a git leaf reads unknown. ``reason`` is a fixed code: no inputs."""
    reasons = _unknown_reasons.get()
    if reasons is not None:
        reasons.add(reason)


def _prefix(directory: str) -> list[str]:
    # Repository config can name an fsmonitor or a hooks path; neither may run.
    return [
        "git",
        "-C",
        directory,
        "--no-optional-locks",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.fsmonitor=false",
    ]


def _environment(directory: str) -> dict[str, str]:
    # Every inherited GIT_* name is dropped and the safe base set by utils/git.py.
    return scrubbed_git_environment(
        {
            "GIT_CONFIG_NOSYSTEM": "1",
            # Never discover a repository above the named directory.
            "GIT_CEILING_DIRECTORIES": os.path.dirname(directory),
            # A partial clone would lazily fetch a missing object: refuse every transport.
            "GIT_ALLOW_PROTOCOL": "none",
            "GIT_NO_LAZY_FETCH": "1",
        }
    )


def _run(directory: str, *args: str, budget: GitBudget | None = None) -> tuple[int, str] | None:
    """Return (exit code, stdout), or None when git can't run, runs out of time or isn't ASCII.

    A spent ``budget`` runs no git and the read is None.
    """
    timeout = GIT_TIMEOUT_SECONDS
    if budget is not None:
        if budget.remaining <= 0:
            note_unknown("budget_spent")
            return None
        timeout = min(GIT_TIMEOUT_SECONDS, budget.remaining)
    started = time.monotonic()
    # Its own session, so a timeout kills the whole group and a child holding the pipe can't
    # outlive the bound.
    outcome = run_git(
        args,
        prefix=_prefix(directory),
        env=_environment(directory),
        timeout=timeout,
        new_session=True,
        output="ascii",
    )
    if budget is not None:
        budget.remaining -= time.monotonic() - started
    if isinstance(outcome, GitFailure):
        note_unknown(outcome.kind)
        return None
    return outcome.returncode, outcome.stdout.strip()


def read_contains(
    directory: str, commit: str, ref: str, budget: GitBudget | None = None
) -> dict | None:
    """Whether ``refs/heads/<ref>`` contains ``commit`` in the repository at ``directory``.

    With a ``budget``, a read that runs out of time is None (unknown), never false.
    """
    if os.pathsep in os.path.dirname(directory):
        # Git splits GIT_CEILING_DIRECTORIES on the path separator, so this ceiling would not
        # apply and git could read a repository above the named one: unknown, with no git run.
        note_unknown("path_separator")
        return None
    # Read the one exact ref. A revision lookup would fall back to refs/tags/refs/heads/<ref> and
    # other DWIM names when the branch is missing.
    head = _run(
        directory,
        "show-ref",
        "--verify",
        "--hash",
        "--end-of-options",
        f"refs/heads/{ref}",
        budget=budget,
    )
    if head is None:
        return None
    if head[0] != 0:
        note_unknown(f"show_ref_exit_{head[0]}")
        return None
    if not _SHA.fullmatch(head[1]):
        note_unknown("bad_output")
        return None
    present = _run(directory, "cat-file", "-e", commit, budget=budget)
    if present is None:
        return None
    if present[0] == 1:
        return {"commit_present": False}
    if present[0] != 0:
        note_unknown(f"cat_file_exit_{present[0]}")
        return None
    kind = _run(directory, "cat-file", "-t", commit, budget=budget)
    if kind is None:
        return None
    if kind[0] != 0:
        note_unknown(f"cat_file_exit_{kind[0]}")
        return None
    if kind[1] != "commit":
        # A tag, tree or blob sha can never be contained: read it unknown, and never peel a tag.
        note_unknown("not_a_commit")
        return None
    ancestry = _run(directory, "merge-base", "--is-ancestor", commit, head[1], budget=budget)
    if ancestry is None:
        return None
    if ancestry[0] not in (0, 1):
        note_unknown(f"merge_base_exit_{ancestry[0]}")
        return None
    return {"ref_head": head[1], "contains": ancestry[0] == 0}
