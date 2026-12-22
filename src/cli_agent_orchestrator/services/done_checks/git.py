"""Read ``git_contains@1`` facts from a local repository: no network, no repository code.

Only four plumbing reads run, each as an argv list with no shell, a timeout and a scrubbed
environment. Every failure reads ``None`` (unknown), never satisfied and never false.

Facts are ``{"ref_head": <sha>, "contains": bool}``, ``{"commit_present": False}`` or ``None``.
"""

import os
import re
import signal
import subprocess

GIT_TIMEOUT_SECONDS: float = 5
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
    # Drop every inherited GIT_* name (GIT_DIR, GIT_WORK_TREE, GIT_INDEX_FILE, GIT_CONFIG*,
    # GIT_EXEC_PATH, GIT_ALTERNATE_OBJECT_DIRECTORIES, ...), as utils/git_baseline.py does.
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environment.update(
        {
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_OPTIONAL_LOCKS": "0",
            "GIT_CONFIG_NOSYSTEM": "1",
            # Never discover a repository above the named directory.
            "GIT_CEILING_DIRECTORIES": os.path.dirname(directory),
            # A partial clone would lazily fetch a missing object: refuse every transport.
            "GIT_ALLOW_PROTOCOL": "none",
            "GIT_NO_LAZY_FETCH": "1",
            "LC_ALL": "C",
            "LANG": "C",
        }
    )
    return environment


def _run(directory: str, *args: str) -> tuple[int, str] | None:
    """Return (exit code, stdout), or None when git can't run or runs out of time."""
    try:
        process = subprocess.Popen(
            [*_prefix(directory), *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=_environment(directory),
            start_new_session=True,
        )
    except (OSError, ValueError):
        return None
    try:
        output, _ = process.communicate(timeout=GIT_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        # Kill the whole session so a child holding the pipe can't outlive the bound.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:
            process.kill()
        process.communicate()
        return None
    try:
        return process.returncode, output.decode("ascii").strip()
    except UnicodeDecodeError:
        return None


def read_contains(directory: str, commit: str, ref: str) -> dict | None:
    """Whether ``refs/heads/<ref>`` contains ``commit`` in the repository at ``directory``."""
    # Read the one exact ref. A revision lookup would fall back to refs/tags/refs/heads/<ref> and
    # other DWIM names when the branch is missing.
    head = _run(
        directory, "show-ref", "--verify", "--hash", "--end-of-options", f"refs/heads/{ref}"
    )
    if head is None or head[0] != 0 or not _SHA.fullmatch(head[1]):
        return None
    present = _run(directory, "cat-file", "-e", commit)
    if present is None:
        return None
    if present[0] == 1:
        return {"commit_present": False}
    if present[0] != 0:
        return None
    kind = _run(directory, "cat-file", "-t", commit)
    if kind is None or kind[0] != 0:
        return None
    if kind[1] != "commit":
        # A tag, tree or blob sha can never be contained: read it unknown, and never peel a tag.
        return None
    ancestry = _run(directory, "merge-base", "--is-ancestor", commit, head[1])
    if ancestry is None or ancestry[0] not in (0, 1):
        return None
    return {"ref_head": head[1], "contains": ancestry[0] == 0}
