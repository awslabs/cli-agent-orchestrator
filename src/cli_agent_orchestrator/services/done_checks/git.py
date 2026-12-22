"""Read ``git_contains@1`` facts from a local repository: no network, no repository code.

Only four plumbing reads run, each as an argv list with no shell, a timeout and a scrubbed
environment. Every failure reads ``None`` (unknown), never satisfied and never false.

Facts are ``{"ref_head": <sha>, "contains": bool}``, ``{"commit_present": False}`` or ``None``.
"""

import os
import re
import time

from cli_agent_orchestrator.utils.git import GitFailure, run_git, scrubbed_git_environment

GIT_TIMEOUT_SECONDS: float = 5
# The git time one refresh may spend in total, across every leaf. It equals how long a second
# refresh waits for the workplace lock (backlog.refresh.REFRESH_WAIT_SECONDS), so a single slow
# repository can no longer make every waiter fail. Leaves left when it runs out read unknown.
GIT_REFRESH_BUDGET_SECONDS: float = 5.0
_SHA = re.compile(r"[0-9a-f]{40}")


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


def _run(directory: str, *args: str, deadline: float | None = None) -> tuple[int, str] | None:
    """Return (exit code, stdout), or None when git can't run, runs out of time or isn't ASCII.

    ``deadline`` is a ``time.monotonic()`` value: past it, no git runs and the read is None.
    """
    timeout = GIT_TIMEOUT_SECONDS
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        timeout = min(GIT_TIMEOUT_SECONDS, remaining)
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
    if isinstance(outcome, GitFailure):
        return None
    return outcome.returncode, outcome.stdout.strip()


def read_contains(
    directory: str, commit: str, ref: str, deadline: float | None = None
) -> dict | None:
    """Whether ``refs/heads/<ref>`` contains ``commit`` in the repository at ``directory``.

    With a ``deadline``, a read that runs out of time is None (unknown), never false.
    """
    if os.pathsep in os.path.dirname(directory):
        # Git splits GIT_CEILING_DIRECTORIES on the path separator, so this ceiling would not
        # apply and git could read a repository above the named one: unknown, with no git run.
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
        deadline=deadline,
    )
    if head is None or head[0] != 0 or not _SHA.fullmatch(head[1]):
        return None
    present = _run(directory, "cat-file", "-e", commit, deadline=deadline)
    if present is None:
        return None
    if present[0] == 1:
        return {"commit_present": False}
    if present[0] != 0:
        return None
    kind = _run(directory, "cat-file", "-t", commit, deadline=deadline)
    if kind is None or kind[0] != 0:
        return None
    if kind[1] != "commit":
        # A tag, tree or blob sha can never be contained: read it unknown, and never peel a tag.
        return None
    ancestry = _run(directory, "merge-base", "--is-ancestor", commit, head[1], deadline=deadline)
    if ancestry is None or ancestry[0] not in (0, 1):
        return None
    return {"ref_head": head[1], "contains": ancestry[0] == 0}
